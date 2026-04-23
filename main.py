import asyncio
import functools
import io
import json
import math
import time
from aiohttp import web, WSMsgType
import pathlib
import argparse

from picamera2 import Picamera2
import RPi.GPIO as GPIO

DIST = pathlib.Path(__file__).parent / 'web' / 'dist'

TRIG_PIN = 22
ECHO_PIN = 27
OBSTACLE_STOP_CM = 50
OBSTACLE_POLL_HZ = 10
ECHO_TIMEOUT_S = 0.03

# Estimation de cap (open-loop). θ=0 au boot = direction initiale du robot.
# Convention compas : rotation positive = horaire (droite).
HEADING_HZ = 50
K_TURN = 3.0               # rad/s à différentiel moteur = 1.0, à calibrer
WORLD_KP = 2.0             # gain de rotation mode monde
WORLD_COS_FLOOR = 0.0      # pas de marche arrière auto
# Atténuation de la rotation, interpolée selon la vitesse linéaire :
# à l'arrêt on tourne vif (pivot sur place), à pleine vitesse on tourne
# doux pour garder le contrôle de course.
TURN_AT_REST = 0.3
TURN_AT_SPEED = 0.1

def _turn_scale(speed):
    """speed ∈ [-1, 1] → scale interpolé entre REST (|speed|=0) et SPEED (|speed|=1)."""
    return TURN_AT_REST + (TURN_AT_SPEED - TURN_AT_REST) * min(1.0, abs(speed))

# -----------------------------------------------------------------------
# État partagé
# -----------------------------------------------------------------------
# 'cmd' est ce que le client a demandé en dernier.
# 'last_cmd_ts' est le timestamp de réception — utilisé par le watchdog.
state = {
    'cmd': 'stop',
    'drive': (0.0, 0.0),  # (x, y) ∈ [-1, 1]² ; y>0 = avant, x>0 = droite
    'last_cmd_ts': 0.0,
    'obstacle_cm': None,
    'obstacle_block': False,
    'override': False,
    'mode': 'tank',           # 'tank' | 'world'
    'heading_rad': 0.0,       # cap estimé, 0 = direction au boot
    'last_heading_ts': 0.0,
    'last_motor': (0.0, 0.0), # (left, right) ∈ [-1,1] — nourrit l'intégrateur
}

from AlphaBot2Demo.RaspberryPi.AlphaBot2.python.AlphaBot2 import AlphaBot2
bot = AlphaBot2()

# AlphaBot2.__init__ a déjà appelé GPIO.setmode(BCM) et GPIO.setwarnings(False).
GPIO.setup(TRIG_PIN, GPIO.OUT, initial=GPIO.LOW)
GPIO.setup(ECHO_PIN, GPIO.IN)

def measure_distance_cm():
    """Renvoie la distance en cm, ou None si l'écho n'est pas revenu avant ECHO_TIMEOUT_S."""
    GPIO.output(TRIG_PIN, GPIO.HIGH)
    time.sleep(0.000015)
    GPIO.output(TRIG_PIN, GPIO.LOW)

    deadline = time.monotonic() + ECHO_TIMEOUT_S
    while not GPIO.input(ECHO_PIN):
        if time.monotonic() > deadline:
            return None
    t1 = time.monotonic()
    while GPIO.input(ECHO_PIN):
        if time.monotonic() > deadline:
            return None
    t2 = time.monotonic()
    return (t2 - t1) * 34000 / 2

# Tuning MJPEG, prio latence puis fps. Tout tweakable en un endroit :
# - SIZE 320x240 : petit, se capture et s'encode vite, JPEGs ~3-5 KB
# - FPS 60 : demi-période de capture ~8 ms (contre 17 ms à 30)
# - QUALITY 30 : toujours lisible pour piloter, JPEGs ~2x plus petits qu'à 60
# - Saturation 0 : rendu N&B, les canaux chroma deviennent plats et compressent
#   quasi gratuitement → encore -20/-30% sur la taille à basse qualité
# Baisser SIZE ou QUALITY encore si WiFi à la ramasse ; baisser FPS si CPU sature.
CAMERA_SIZE = (320, 240)
CAMERA_FPS = 60
JPEG_QUALITY = 30

picam = Picamera2()
picam.configure(picam.create_video_configuration(
    main={"size": CAMERA_SIZE, "format": "YUV420"},  # YUV420 = chemin JPEG le plus direct
    controls={"FrameRate": float(CAMERA_FPS), "Saturation": 0.0},
    buffer_count=2,
))
picam.options["quality"] = JPEG_QUALITY
picam.start()

# Approximation (left, right) ∈ [-1,1]² pour chaque commande discrète,
# utilisée uniquement par l'intégrateur de cap.
_CMD_MOTOR = {
    'forward':  ( 1.0,  1.0),
    'backward': (-1.0, -1.0),
    'left':     (-1.0,  1.0),
    'right':    ( 1.0, -1.0),
    'stop':     ( 0.0,  0.0),
}

def apply_cmd(cmd):
    """Traduit une commande en action sur les moteurs."""
    if cmd == 'forward' and state['obstacle_block'] and not state['override']:
        print(f"[obstacle] forward bloqué, distance={state['obstacle_cm']}")
        cmd = 'stop'
        state['cmd'] = 'stop'
    print(f'[motor] {cmd}')
    state['last_motor'] = _CMD_MOTOR.get(cmd, (0.0, 0.0))
    getattr(bot, cmd)()

MAX_DRIVE = 95

def _set_motors(left, right):
    """Applique (left, right) ∈ [-1,1]² aux moteurs (+ = avance) et met à jour
    last_motor pour l'intégrateur de cap.
    Deux corrections vs. l'API brute de setMotor :
    - signe négatif : setMotor+ = recul sur AlphaBot2.py, donc on inverse.
    - swap des args : sur ce châssis le moteur gauche est câblé sur AIN
      (2e arg de setMotor) et le moteur droit sur BIN (1er arg)."""
    state['last_motor'] = (left, right)
    if left == 0 and right == 0:
        bot.stop()
        return
    bot.setMotor(-int(right * MAX_DRIVE), -int(left * MAX_DRIVE))

def apply_drive(x, y):
    """Mode tank : y = avance (-1..1), x = rotation (-1..1)."""
    if y > 0 and state['obstacle_block'] and not state['override']:
        y = 0.0
    x_turn = x * _turn_scale(y)
    left  = max(-1.0, min(1.0, y + x_turn))
    right = max(-1.0, min(1.0, y - x_turn))
    _set_motors(left, right)

def apply_drive_world(x, y):
    """Mode monde : (x, y) est la direction cible dans le repère monde.
    Le robot tourne et avance simultanément pour s'aligner et progresser."""
    r = min(1.0, math.hypot(x, y))
    if r == 0:
        _set_motors(0.0, 0.0)
        return
    phi   = math.atan2(x, y)                      # cible compas (0 = nord)
    theta = state['heading_rad']
    e     = (phi - theta + math.pi) % (2 * math.pi) - math.pi

    linear  = r * max(WORLD_COS_FLOOR, math.cos(e))
    angular = max(-1.0, min(1.0, WORLD_KP * e / math.pi * _turn_scale(linear)))

    if linear > 0 and state['obstacle_block'] and not state['override']:
        linear = 0.0

    left  = max(-1.0, min(1.0, linear + angular))
    right = max(-1.0, min(1.0, linear - angular))
    _set_motors(left, right)

# -----------------------------------------------------------------------
# Handler WebSocket
# -----------------------------------------------------------------------
async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=20)  # ping auto toutes les 20 s
    await ws.prepare(request)
    request.app['ws_clients'].add(ws)
    print('[ws] client connecté')

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue

                # Ping applicatif pour mesure de RTT côté client
                if data.get('type') == 'ping':
                    await ws.send_json({'type': 'pong', 't': data.get('t')})
                    continue

                if data.get('type') == 'heartbeat':
                    state['last_cmd_ts'] = time.monotonic()  # juste mettre à jour le timestamp
                    continue

                if data.get('type') == 'override':
                    state['override'] = bool(data.get('value'))
                    print(f"[override] {'ON' if state['override'] else 'OFF'}")
                    continue

                if data.get('type') == 'mode':
                    value = data.get('value')
                    if value in ('tank', 'world'):
                        state['mode'] = value
                        print(f"[mode] {value}")
                    continue

                if data.get('type') == 'reset_heading':
                    state['heading_rad'] = 0.0
                    print('[heading] reset')
                    continue

                cmd = data.get('cmd')
                if cmd in ('forward', 'backward', 'left', 'right', 'stop'):
                    state['cmd'] = cmd
                    state['drive'] = (0.0, 0.0)
                    state['last_cmd_ts'] = time.monotonic()
                    apply_cmd(cmd)
                elif cmd == 'drive':
                    try:
                        x = max(-1.0, min(1.0, float(data.get('x', 0))))
                        y = max(-1.0, min(1.0, float(data.get('y', 0))))
                    except (TypeError, ValueError):
                        continue
                    state['cmd'] = 'drive'
                    state['drive'] = (x, y)
                    state['last_cmd_ts'] = time.monotonic()
                    if state['mode'] == 'world':
                        apply_drive_world(x, y)
                    else:
                        apply_drive(x, y)

            elif msg.type == WSMsgType.ERROR:
                print(f'[ws] erreur : {ws.exception()}')
                break
    finally:
        request.app['ws_clients'].discard(ws)
        print('[ws] client déconnecté → stop + override OFF')
        state['cmd'] = 'stop'
        state['override'] = False  # sécurité : pas d'override qui survive à la déconnexion
        apply_cmd('stop')

    return ws

# -----------------------------------------------------------------------
# Handler caméra (MJPEG sur HTTP)
# -----------------------------------------------------------------------
async def camera_handler(request):
    boundary = 'frame'
    resp = web.StreamResponse(status=200, headers={
        'Content-Type': f'multipart/x-mixed-replace; boundary=--{boundary}',
        'Cache-Control': 'no-cache',
    })
    await resp.prepare(request)
    loop = asyncio.get_running_loop()
    print('[camera] client connecté')
    try:
        while True:
            buf = io.BytesIO()
            # capture_file bloque dans le thread jusqu'à ce que la caméra ait
            # une nouvelle frame, donc la boucle tourne naturellement à CAMERA_FPS
            # sans qu'on ait besoin d'un sleep. Tout sleep ajouté ici = latence
            # ajoutée pour rien.
            await loop.run_in_executor(
                None, functools.partial(picam.capture_file, buf, format='jpeg')
            )
            jpeg = buf.getvalue()
            await resp.write(
                f'--{boundary}\r\nContent-Type: image/jpeg\r\n'
                f'Content-Length: {len(jpeg)}\r\n\r\n'.encode()
                + jpeg + b'\r\n'
            )
    except (asyncio.CancelledError, ConnectionResetError):
        pass
    finally:
        print('[camera] client déconnecté')
    return resp

# -----------------------------------------------------------------------
# Watchdog : si aucune commande depuis WATCHDOG_MS, on coupe les moteurs
# -----------------------------------------------------------------------
WATCHDOG_MS = 1000

async def watchdog():
    while True:
        await asyncio.sleep(0.1)
        if state['cmd'] != 'stop':
            age_ms = (time.monotonic() - state['last_cmd_ts']) * 1000
            if age_ms > WATCHDOG_MS:
                print(f'[watchdog] {age_ms:.0f} ms sans signal → stop')
                state['cmd'] = 'stop'
                apply_cmd('stop')

# -----------------------------------------------------------------------
# Intégrateur de cap open-loop : ω ≈ K_TURN * (left − right) / 2.
# Dérive attendue, un bouton reset est prévu côté UI.
# -----------------------------------------------------------------------
async def heading_integrator():
    period = 1 / HEADING_HZ
    state['last_heading_ts'] = time.monotonic()
    while True:
        await asyncio.sleep(period)
        now = time.monotonic()
        dt = now - state['last_heading_ts']
        state['last_heading_ts'] = now
        left, right = state['last_motor']
        omega = K_TURN * (left - right) / 2
        theta = state['heading_rad'] + omega * dt
        state['heading_rad'] = (theta + math.pi) % (2 * math.pi) - math.pi

# -----------------------------------------------------------------------
# Monitoring capteur ultrason : met à jour l'état obstacle et pousse la
# télémétrie aux clients WS. Coupe immédiatement un `forward` en cours.
# -----------------------------------------------------------------------
async def obstacle_monitor(app):
    loop = asyncio.get_running_loop()
    period = 1 / OBSTACLE_POLL_HZ
    while True:
        # Mesure bloquante → dans un thread pour ne pas figer l'event loop.
        d = await loop.run_in_executor(None, measure_distance_cm)
        state['obstacle_cm'] = d
        blocked = d is not None and d < OBSTACLE_STOP_CM
        state['obstacle_block'] = blocked

        if blocked and not state['override']:
            if state['cmd'] == 'forward':
                print(f'[obstacle] {d:.1f} cm → stop')
                state['cmd'] = 'stop'
                bot.stop()
                state['last_motor'] = (0.0, 0.0)
            elif state['cmd'] == 'drive':
                x, y = state['drive']
                # En tank: avance = y. En world: avance = y*cos(e). Dans les deux cas,
                # on re-route la dernière commande, qui recalcule en voyant obstacle_block.
                if state['mode'] == 'world':
                    if y != 0 or x != 0:
                        apply_drive_world(x, y)
                elif y > 0:
                    print(f'[obstacle] {d:.1f} cm → drive y clampé à 0')
                    state['drive'] = (x, 0.0)
                    apply_drive(x, 0.0)

        payload = {
            'type': 'telemetry',
            'distance_cm': d,
            'obstacle': blocked,
            'override': state['override'],
            'mode': state['mode'],
            'heading_deg': math.degrees(state['heading_rad']),
        }
        for ws in list(app['ws_clients']):
            try:
                await ws.send_json(payload)
            except ConnectionResetError:
                pass

        await asyncio.sleep(period)

# -----------------------------------------------------------------------
# Setup application
# -----------------------------------------------------------------------
async def on_startup(app):
    app['ws_clients'] = set()
    app['watchdog'] = asyncio.create_task(watchdog())
    app['obstacle'] = asyncio.create_task(obstacle_monitor(app))
    app['heading'] = asyncio.create_task(heading_integrator())

async def on_cleanup(app):
    app['watchdog'].cancel()
    app['obstacle'].cancel()
    app['heading'].cancel()
    apply_cmd('stop')   # sécurité : à l'extinction du serveur
    GPIO.output(TRIG_PIN, GPIO.LOW)

async def index(request):
    return web.FileResponse(DIST / 'index.html')

app = web.Application()
app.on_startup.append(on_startup)
app.on_cleanup.append(on_cleanup)

app.router.add_get('/ws', ws_handler)                         # avant tout
app.router.add_get('/camera', camera_handler)                 # flux MJPEG
app.router.add_static('/assets/', path=DIST / 'assets')       # JS/CSS buildés
app.router.add_get('/', index)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='AlphaBot2 web control server')
    parser.add_argument('-p', '--port', type=int, default=80,
                        help='port d\'écoute (défaut: 80)')
    parser.add_argument('-H', '--host', default='0.0.0.0',
                        help='interface d\'écoute (défaut: 0.0.0.0)')
    args = parser.parse_args()

    web.run_app(app, host=args.host, port=args.port)