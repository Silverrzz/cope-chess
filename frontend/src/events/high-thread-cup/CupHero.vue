<script setup lang="ts">
import EventArchiveHero from "../EventArchiveHero.vue";
import CupArt from "./CupArt.vue";
import CupCircuit from "./CupCircuit.vue";
import { cupPreview, cupTheme } from "./preview";
defineProps<{ nowMs: number }>();
</script>

<template>
  <EventArchiveHero class="cup-archive" :summary="cupPreview" :destination="{ name: 'high-thread-cup-preview' }" :now-ms="nowMs" :style="cupTheme">
    <template #backdrop><CupCircuit /><span class="cup-spec"><span>16 January 2027 · 17:00 UTC</span><span>240 threads / engine</span></span></template>
    <template #title>High Thread<br>Cup <span class="cup-test">Test</span></template>
    <template #art><CupArt /></template>
  </EventArchiveHero>
</template>

<style scoped>
.cup-archive { background: radial-gradient(ellipse at 80% 50%, #49311e25, transparent 60%), #100e0c; }
.cup-spec { display: flex; flex-wrap: wrap; justify-content: end; gap: .6rem 1.5rem; position: absolute; top: 2rem; right: clamp(2rem, 6vw, 6.5rem); color: #c6a47d; font: 600 .65rem ui-monospace, monospace; letter-spacing: .13em; text-transform: uppercase; }
.cup-test { color: #e9b77c; }
.cup-archive :deep(.event-hero-art) { width: clamp(13rem, 22vw, 22rem); right: clamp(3rem, 9vw, 11rem); }
@media(max-width: 700px) { .cup-spec { right: 1.25rem; }.cup-archive :deep(.event-hero-art) { right: 1rem; width: 13rem; top: 28%; opacity: .14; } }
</style>
