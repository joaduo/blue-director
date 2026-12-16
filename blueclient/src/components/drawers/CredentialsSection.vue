<script setup lang="ts">
import { onMounted, ref } from 'vue'
import {
  Check,
  KeyRound,
  LoaderCircle,
  RefreshCw,
  Trash2,
  X,
} from 'lucide-vue-next'
import IconButton from '../ui/IconButton.vue'
import {
  secretDelete,
  secretSet,
  secretsList,
  type SecretStatus,
} from '../../services/api/secrets'
import { apiErrorText } from '../../services/api/http'
import { useUiStore } from '../../stores/ui'

/** The writable-secrets panel: status dots + name/target per row,
 * a write-only input on demand (the value never comes back), and a
 * two-step delete. The allowlist lives server-side in
 * `agent.secrets` — this drawer only renders what the director
 * offers. */
const ui = useUiStore()

const secrets = ref<SecretStatus[]>([])
const loading = ref(true)
const editing = ref<string | null>(null)
const draft = ref('')
const confirmingDelete = ref<string | null>(null)
const busy = ref<string | null>(null)

async function refresh() {
  try {
    secrets.value = (await secretsList()).secrets
  } catch (e) {
    secrets.value = []
    ui.toast(`Secrets unavailable — ${apiErrorText(e)}`, 'error')
  } finally {
    loading.value = false
  }
}
onMounted(refresh)

function openEdit(s: SecretStatus) {
  editing.value = s.name
  draft.value = ''
  confirmingDelete.value = null
}

function closeEdit() {
  editing.value = null
  draft.value = ''
}

async function submit(s: SecretStatus) {
  const value = draft.value
  if (!value || busy.value) return
  busy.value = s.name
  try {
    const res = await secretSet(s.name, value)
    ui.toast(`${s.name} ${res.verb}`, 'success')
    closeEdit()
    await refresh()
  } catch (e) {
    ui.toast(`${s.name} failed — ${apiErrorText(e)}`, 'error')
  } finally {
    busy.value = null
  }
}

async function remove(s: SecretStatus) {
  // Two-step confirm — first click arms, the second deletes.
  if (confirmingDelete.value !== s.name) {
    confirmingDelete.value = s.name
    return
  }
  confirmingDelete.value = null
  busy.value = s.name
  try {
    await secretDelete(s.name)
    ui.toast(`${s.name} deleted`, 'success')
    await refresh()
  } catch (e) {
    ui.toast(`Delete ${s.name} failed — ${apiErrorText(e)}`, 'error')
  } finally {
    busy.value = null
  }
}
</script>

<template>
  <section class="border-b border-zinc-800 px-3 py-3">
    <div class="mb-2 flex items-center justify-between">
      <h3
        class="text-[11px] font-medium uppercase tracking-wider text-zinc-500"
      >
        Credentials
      </h3>
      <IconButton
        tip="Refresh secret status"
        :disabled="loading"
        @click="refresh"
      >
        <RefreshCw class="h-3.5 w-3.5" :class="loading && 'animate-spin'" />
      </IconButton>
    </div>

    <p
      v-if="!loading && secrets.length === 0"
      class="text-[10px] leading-snug text-zinc-600"
    >
      No writable secrets — the server's
      <code class="text-zinc-500">agent.secrets</code> list is empty.
    </p>

    <div
      v-for="s in secrets"
      :key="s.name"
      class="group py-1"
    >
      <div class="flex items-center gap-2">
        <span
          class="h-1.5 w-1.5 shrink-0 rounded-full"
          :class="
            s.set === null
              ? 'bg-zinc-700'
              : s.set
                ? 'bg-emerald-500'
                : 'bg-zinc-600 ring-1 ring-zinc-500'
          "
          :title="
            s.set === null
              ? 'Status unknown — keeper unreachable for this target'
              : s.set
                ? 'Set'
                : 'Not set'
          "
        />
        <span class="min-w-0 flex-1 truncate text-sm text-zinc-200">{{
          s.name
        }}</span>
        <LoaderCircle
          v-if="busy === s.name"
          class="h-3.5 w-3.5 animate-spin text-sky-400"
        />
        <template v-else>
          <IconButton
            :tip="
              s.set
                ? `Update ${s.name} — writes a new value; the current one never shows`
                : `Set ${s.name}`
            "
            :active="editing === s.name"
            @click="editing === s.name ? closeEdit() : openEdit(s)"
          >
            <KeyRound class="h-3.5 w-3.5" />
          </IconButton>
          <IconButton
            v-if="s.set"
            :tip="
              confirmingDelete === s.name
                ? `Confirm delete ${s.name} — click again to remove it`
                : `Delete ${s.name}`
            "
            :armed="confirmingDelete === s.name"
            :class="confirmingDelete === s.name && 'text-red-400'"
            @click="remove(s)"
          >
            <Trash2 class="h-3.5 w-3.5" />
          </IconButton>
        </template>
      </div>
      <div class="truncate pl-3.5 text-[10px] text-zinc-600">
        {{ s.target }}
      </div>
      <div v-if="editing === s.name" class="mt-1 flex items-center gap-1.5 pl-3.5">
        <input
          v-model="draft"
          type="password"
          :placeholder="`new ${s.name}`"
          autocomplete="off"
          class="min-w-0 flex-1 rounded border border-zinc-700 bg-zinc-950 px-2 py-1 text-sm text-zinc-200 outline-none focus:border-sky-500"
          @keydown.enter="submit(s)"
          @keydown.escape="closeEdit"
        />
        <IconButton
          tip="Save — writes through the director into the vault"
          :disabled="!draft"
          @click="submit(s)"
        >
          <Check class="h-3.5 w-3.5 text-emerald-400" />
        </IconButton>
        <IconButton tip="Cancel" @click="closeEdit">
          <X class="h-3.5 w-3.5" />
        </IconButton>
      </div>
    </div>

    <p v-if="secrets.length" class="mt-2 text-[10px] leading-snug text-zinc-600">
      Write-only: values go into the vault and never come back —
      delete is a separate action.
    </p>
  </section>
</template>
