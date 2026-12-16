<script setup lang="ts">
import { ref } from 'vue'
import { KeyRound } from 'lucide-vue-next'
import { authUser, saveCredentials } from '../../services/auth'

/** Forced-login modal: shown once a request is rejected (HTTP 401 /
 * WS close 4401). Credentials persist in localStorage and the page
 * reloads so every socket and REST call re-runs authenticated —
 * wrong credentials simply bring the modal back. */
const user = ref(authUser.value ?? '')
const password = ref('')

async function submit() {
  if (!user.value.trim()) return
  await saveCredentials(user.value.trim(), password.value)
  location.reload()
}
</script>

<template>
  <div
    class="fixed inset-0 z-50 flex items-center justify-center bg-zinc-950/80 backdrop-blur-sm"
  >
    <form
      class="w-72 rounded-lg border border-zinc-700 bg-zinc-900 p-4 shadow-2xl"
      @submit.prevent="submit"
    >
      <div class="mb-3 flex items-center gap-2">
        <KeyRound class="h-4 w-4 text-sky-400" />
        <h2 class="text-sm font-semibold text-zinc-100">
          Server login
        </h2>
      </div>
      <p class="mb-3 text-xs leading-snug text-zinc-500">
        The secretary requires a user and password (the `auth:` pair in
        its config). They are stored in this browser only.
      </p>
      <label class="mb-2 block">
        <span class="mb-1 block text-[10px] uppercase tracking-wider text-zinc-500"
          >User</span
        >
        <input
          v-model="user"
          type="text"
          autocomplete="username"
          autofocus
          class="w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-200 outline-none focus:border-sky-500"
        />
      </label>
      <label class="mb-4 block">
        <span class="mb-1 block text-[10px] uppercase tracking-wider text-zinc-500"
          >Password</span
        >
        <input
          v-model="password"
          type="password"
          autocomplete="current-password"
          class="w-full rounded border border-zinc-700 bg-zinc-950 px-2 py-1.5 text-sm text-zinc-200 outline-none focus:border-sky-500"
        />
      </label>
      <button
        type="submit"
        :disabled="!user.trim()"
        class="w-full rounded bg-sky-600 px-3 py-1.5 text-sm font-medium text-white transition-colors hover:bg-sky-500 disabled:cursor-not-allowed disabled:opacity-40"
      >
        Connect
      </button>
    </form>
  </div>
</template>
