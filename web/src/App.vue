<script setup lang="ts">
import {computed, ref, watch} from 'vue'
import { useWebSocket, useGamepad, useRafFn } from '@vueuse/core'

const domain = window.location.hostname

const { status, send: sendRaw, data } = useWebSocket(`ws://${domain}/ws`)

const heartbeatInterval = ref<number | null>()
const distanceCm = ref<number | null>(null)
const obstacle = ref(false)
const override = ref(false)
const mode = ref<'tank' | 'world'>('tank')
const headingDeg = ref(0)

watch(data, (raw) => {
  if (typeof raw !== 'string') return
  try {
    const msg = JSON.parse(raw)
    if (msg.type === 'telemetry') {
      distanceCm.value = msg.distance_cm
      obstacle.value = !!msg.obstacle
      if (typeof msg.heading_deg === 'number') headingDeg.value = msg.heading_deg
    }
  } catch { /* pong binaire ou message non-JSON, on ignore */ }
})

const send = (message: any) => {
  sendRaw(JSON.stringify(message))
}

const toggleMode = () => {
  mode.value = mode.value === 'tank' ? 'world' : 'tank'
  send({ type: 'mode', value: mode.value })
}

const resetHeading = () => {
  send({ type: 'reset_heading' })
}

const startCmd = (message: string) => {
  // Protège contre un startCmd rappelé sans stopCmd entre (touch, ou dpad
  // enchaîné) : sinon l'ancien interval fuit et les heartbeats s'accumulent.
  if (heartbeatInterval.value) clearInterval(heartbeatInterval.value)
  send({cmd: message})
  heartbeatInterval.value = setInterval(() => {
    send({type: 'heartbeat'})
  }, 500)
}

const stopCmd = () => {
  if (heartbeatInterval.value) {
    clearInterval(heartbeatInterval.value)
    heartbeatInterval.value = null
  }
  send({cmd: 'stop'})
}

const toggleOverride = () => {
  override.value = !override.value
  send({type: 'override', value: override.value})
}

// --- Gamepad ----------------------------------------------------------------
const { gamepads, isSupported: gamepadSupported } = useGamepad()
const pad = computed(() => gamepads.value[0] ?? null)

const DEADZONE = 0.15
const SEND_INTERVAL_MS = 50  // 20 Hz — marge sous le watchdog serveur (1000 ms)

let lastDriveSent = { x: 0, y: 0, ts: 0 }

const applyDeadzone = (rawX: number, rawY: number) => {
  const mag = Math.hypot(rawX, rawY)
  if (mag < DEADZONE) return { x: 0, y: 0 }
  const scaled = (mag - DEADZONE) / (1 - DEADZONE)
  return { x: (rawX / mag) * scaled, y: (rawY / mag) * scaled }
}

useRafFn(() => {
  const p = pad.value
  if (!p) return

  const rawX = p.axes[0] ?? 0
  const rawY = -(p.axes[1] ?? 0)
  const { x, y } = applyDeadzone(rawX, rawY)

  const now = performance.now()
  const wasIdle = lastDriveSent.x === 0 && lastDriveSent.y === 0
  const isIdle = x === 0 && y === 0

  if (isIdle && wasIdle) return
  if (now - lastDriveSent.ts < SEND_INTERVAL_MS) return

  if (isIdle) send({ cmd: 'stop' })
  else send({ cmd: 'drive', x, y })

  lastDriveSent = { x, y, ts: now }
})

const wsOk = computed(() => status.value === 'OPEN')

// --- Plein écran ------------------------------------------------------------
// 'off' : HUD + vidéo normale
// 'clean' : vidéo seule, fond noir
// 'fancy' : vidéo seule + fond vidéo cover floutée (2e flux MJPEG — plus joli
//           mais double la bande passante caméra ; à fuir si ça saccade)
const fsMode = ref<'off' | 'clean' | 'fancy'>('off')
const cycleFullscreen = () => {
  fsMode.value = fsMode.value === 'off' ? 'fancy'
              : fsMode.value === 'fancy' ? 'clean'
              : 'off'
}
const isFullscreen = computed(() => fsMode.value !== 'off')
</script>

<template>
  <div class="stage" :class="{ fullscreen: isFullscreen, fancy: fsMode === 'fancy' }">
    <img
      v-if="fsMode === 'fancy'"
      :src="'/camera'"
      alt=""
      aria-hidden="true"
      class="cam-bg"
    />
    <img :src="'/camera'" alt="" class="cam" />

    <div v-if="!isFullscreen" class="hud hud-top">
      <span class="badge" :class="{ ok: wsOk, ko: !wsOk }" :title="status">●</span>
      <span class="badge">
        {{ distanceCm === null ? '—' : distanceCm.toFixed(0) + ' cm' }}
      </span>
      <span class="badge">⇡ {{ headingDeg.toFixed(0) }}°</span>
      <span class="badge" :class="{ 'mode-world': mode === 'world' }">
        {{ mode === 'world' ? 'MONDE' : 'TANK' }}
      </span>
      <span v-if="obstacle && !override" class="badge alert">OBSTACLE</span>
      <span v-if="override" class="badge warn">OVERRIDE</span>
      <span v-if="gamepadSupported && pad" class="badge">🎮</span>
    </div>

    <div v-if="!isFullscreen" class="hud hud-actions">
      <button class="pill" :class="{ active: override }" @click="toggleOverride">
        Override
      </button>
      <button class="pill" :class="{ active: mode === 'world' }" @click="toggleMode">
        {{ mode === 'world' ? 'Monde' : 'Tank' }}
      </button>
      <button class="pill" v-if="mode === 'world'" @click="resetHeading">
        ↺ cap
      </button>
      <button class="pill icon" @click="cycleFullscreen" title="Plein écran">⛶</button>
    </div>

    <button
      v-if="isFullscreen"
      class="fs-exit"
      @click="cycleFullscreen"
      :title="fsMode === 'fancy' ? 'Plein écran (fond noir)' : 'Quitter plein écran'"
    >⛶</button>

    <div v-if="!isFullscreen" class="dpad hud">
      <button
        class="dpad-btn up"
        :class="{ disabled: obstacle && !override }"
        @mousedown="startCmd('forward')" @mouseup="stopCmd" @mouseleave="stopCmd"
        @touchstart.prevent="startCmd('forward')" @touchend.prevent="stopCmd"
      >▲</button>
      <button
        class="dpad-btn left"
        @mousedown="startCmd('left')" @mouseup="stopCmd" @mouseleave="stopCmd"
        @touchstart.prevent="startCmd('left')" @touchend.prevent="stopCmd"
      >◀</button>
      <button
        class="dpad-btn right"
        @mousedown="startCmd('right')" @mouseup="stopCmd" @mouseleave="stopCmd"
        @touchstart.prevent="startCmd('right')" @touchend.prevent="stopCmd"
      >▶</button>
      <button
        class="dpad-btn down"
        @mousedown="startCmd('backward')" @mouseup="stopCmd" @mouseleave="stopCmd"
        @touchstart.prevent="startCmd('backward')" @touchend.prevent="stopCmd"
      >▼</button>
    </div>
  </div>
</template>

<style>
html, body, #app {
  height: 100%;
  width: 100%;
  overflow: hidden;
  background: #000;
}
</style>

<style scoped>
.stage {
  position: fixed;
  inset: 0;
  background: #000;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  color: #ecf0f1;
  overflow: hidden;
}

.cam {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: contain;
  display: block;
  z-index: 1;
}

.cam-bg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
  filter: blur(28px) saturate(1.4);
  opacity: 0.35;
  transform: scale(1.08); /* masque les bords délavés par le blur */
  pointer-events: none;
  z-index: 0;
}

.fs-exit {
  position: absolute;
  top: 0.75rem;
  right: 0.75rem;
  z-index: 3;
  width: 2.2rem;
  height: 2.2rem;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.15);
  background: rgba(0, 0, 0, 0.35);
  backdrop-filter: blur(6px);
  color: rgba(236, 240, 241, 0.7);
  font-size: 1rem;
  cursor: pointer;
  opacity: 0.4;
  transition: opacity 0.15s ease, background 0.15s ease;
}
.fs-exit:hover { opacity: 1; background: rgba(0, 0, 0, 0.7); }

.hud {
  position: absolute;
  z-index: 2;
  pointer-events: none;
}
.hud > * { pointer-events: auto; }

.hud-top {
  top: 0.75rem;
  left: 0.75rem;
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  max-width: calc(100% - 1.5rem);
}

.hud-actions {
  top: 0.75rem;
  right: 0.75rem;
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  justify-content: flex-end;
}

.badge {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  padding: 0.25rem 0.55rem;
  border-radius: 999px;
  background: rgba(0, 0, 0, 0.55);
  backdrop-filter: blur(6px);
  font-size: 0.8rem;
  line-height: 1;
  letter-spacing: 0.03em;
  border: 1px solid rgba(255, 255, 255, 0.1);
}
.badge.ok { color: #2ecc71; }
.badge.ko { color: #e74c3c; }
.badge.alert {
  background: rgba(192, 57, 43, 0.85);
  border-color: #c0392b;
  font-weight: 700;
}
.badge.warn {
  background: rgba(230, 126, 34, 0.85);
  border-color: #e67e22;
  font-weight: 700;
}
.badge.mode-world {
  background: rgba(26, 188, 156, 0.85);
  border-color: #1abc9c;
}

.pill {
  padding: 0.4rem 0.85rem;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.2);
  background: rgba(0, 0, 0, 0.55);
  backdrop-filter: blur(6px);
  color: #ecf0f1;
  font: inherit;
  font-size: 0.85rem;
  cursor: pointer;
  transition: background 0.1s ease, border-color 0.1s ease;
}
.pill:hover { background: rgba(0, 0, 0, 0.8); }
.pill.active {
  background: rgba(230, 126, 34, 0.9);
  border-color: #e67e22;
  color: #fff;
  font-weight: 600;
}
.pill.icon {
  padding: 0.4rem 0.6rem;
  line-height: 1;
}

.dpad {
  bottom: 1rem;
  left: 50%;
  transform: translateX(-50%);
  display: grid;
  grid-template-columns: repeat(3, 60px);
  grid-template-rows: repeat(3, 60px);
  gap: 4px;
  user-select: none;
}

.dpad-btn {
  width: 60px;
  height: 60px;
  font-size: 1.3rem;
  border: 1px solid rgba(255, 255, 255, 0.15);
  border-radius: 10px;
  background: rgba(0, 0, 0, 0.55);
  backdrop-filter: blur(6px);
  color: #ecf0f1;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: background 0.08s ease, transform 0.08s ease;
}
.dpad-btn:hover { background: rgba(0, 0, 0, 0.8); }
.dpad-btn:active {
  background: rgba(26, 188, 156, 0.9);
  transform: scale(0.95);
}
.dpad-btn.disabled { opacity: 0.35; }

.up    { grid-column: 2; grid-row: 1; }
.left  { grid-column: 1; grid-row: 2; }
.right { grid-column: 3; grid-row: 2; }
.down  { grid-column: 2; grid-row: 3; }
</style>
