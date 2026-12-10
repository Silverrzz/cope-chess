<script setup lang="ts">
const dies = [{ x: 200, y: 140 }, { x: 1120, y: 260 }, { x: 600, y: 640 }, { x: 1360, y: 880 }];
</script>

<template>
  <svg class="cup-circuit" viewBox="0 0 1600 1000" preserveAspectRatio="xMidYMid slice" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
    <g fill="none" stroke="currentColor" stroke-width="1">
      <g v-for="die in dies" :key="`${die.x}-${die.y}`">
        <rect :x="die.x" :y="die.y" width="80" height="80" rx="3" />
        <rect :x="die.x + 14" :y="die.y + 14" width="52" height="52" rx="1" />
      </g>
      <g v-for="n in 4" :key="n">
        <path :d="`M-100 ${146+n*10}H200 M280 ${146+n*10}H${440+n*10}L${560+n*10} ${266+n*10}H1120 M1200 ${266+n*10}H1700`" />
        <path :d="`M${206+n*10} -100V140 M${206+n*10} 220V${360+n*10}L${502+n*10} ${656+n*10}H600`" />
        <path :d="`M${1126+n*10} -100V260 M${1126+n*10} 340V${560+n*10}L${1366+n*10} ${800+n*10}V880`" />
        <path :d="`M-100 ${646+n*10}H600 M680 ${646+n*10}H${920+n*10}L${1160+n*10} ${886+n*10}H1360 M1440 ${886+n*10}H1700`" />
        <path :d="`M${606+n*10} 720V1100 M${1366+n*10} 960V1100`" />
      </g>
    </g>
  </svg>
</template>

<style scoped>
.cup-circuit { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; color: #e9b77c; opacity: .055; }
</style>
