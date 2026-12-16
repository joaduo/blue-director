package com.bluesmart.recorder.ui.sms

import android.Manifest
import android.content.Intent
import android.net.Uri
import android.provider.Settings
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.sms.SimSubscription
import com.bluesmart.recorder.sms.SmsPrefs
import com.bluesmart.recorder.sms.SmsSim
import com.bluesmart.recorder.stt.EngineKind
import com.bluesmart.recorder.stt.LanguageInfo
import com.bluesmart.recorder.stt.LanguageStatus
import com.bluesmart.recorder.stt.SourceKind
import com.bluesmart.recorder.ui.components.Dropdown
import com.bluesmart.recorder.ui.components.SwitchRow
import com.bluesmart.recorder.ui.components.Tip
import kotlinx.coroutines.delay
import java.util.Locale

/**
 * The shared bodies of the SMS settings sections — the settings screen
 * wraps each in a collapsible card, the SMS view's quick settings renders
 * the pinned ones expanded. Sections of other screens render nothing.
 */
@Composable
fun SmsSectionBody(section: QuickSection, viewModel: SmsSettingsViewModel = viewModel()) {
    val state by viewModel.state.collectAsStateWithLifecycle()
    when (section) {
        QuickSection.SMS -> SmsSection(state, viewModel)
        QuickSection.SMS_BOTTOM_BAR -> SmsBottomBarSection(state, viewModel)
        QuickSection.STT -> SttSection(state, viewModel)
        else -> Unit
    }
}

/**
 * The SMS bar's own bottom-bar pick — the same [BottomBarButton] set the
 * connected bar chooses from, persisted independently. The list mirrors
 * the bar: top-to-bottom reads left-to-right.
 */
@Composable
private fun SmsBottomBarSection(state: SmsSettingsState, viewModel: SmsSettingsViewModel) {
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(
            "Quick toggles next to the record button — the SMS bar's own set, independent of the Blue bar's",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        BottomBarButton.SMS_ORDER.forEach { button ->
            SwitchRow(button.label, button in state.bottomButtons) {
                viewModel.setBottomButton(button, it)
            }
        }
    }
}

/** The server phone number, the sending SIM, the all-vs-last verbosity and the history reset. */
@Composable
private fun SmsSection(state: SmsSettingsState, viewModel: SmsSettingsViewModel) {
    // Returning from the system permission dialog or app settings
    // re-lists the subscriptions.
    LifecycleResumeEffect(Unit) {
        viewModel.refreshSims()
        viewModel.refreshVoices()
        onPauseOrDispose { }
    }
    OutlinedTextField(
        value = state.serverNumber,
        onValueChange = viewModel::setServerNumber,
        label = { Text("Server phone number") },
        placeholder = { Text("+54911…") },
        singleLine = true,
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Phone, autoCorrectEnabled = false),
        modifier = Modifier.fillMaxWidth(),
    )
    SendingSim(state, viewModel)
    SwitchRow(
        "Every spoken reply (v=all)",
        state.verbosity == SmsPrefs.VERBOSITY_ALL,
    ) { viewModel.setVerbosity(if (it) SmsPrefs.VERBOSITY_ALL else SmsPrefs.VERBOSITY_LAST) }
    SpeechLanguage(state, viewModel)
    ClearHistoryRow(viewModel)
    Text(
        "Changes ride the next SMS as a __hdr control line. An empty history makes the next send a first-session config sync.",
        style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
}

/**
 * Which SIM outbound SMS leaves on, by availability: without
 * READ_PHONE_STATE an ask row (a still-denied launch also offers the
 * system settings — permanent denial makes the dialog a no-op); under
 * two subscriptions a quiet note — the platform default sends; with
 * more, the picker dropdown ("Default SIM" plus each subscription's
 * label). The send path resolves the persisted pick per message.
 */
@Composable
private fun SendingSim(state: SmsSettingsState, viewModel: SmsSettingsViewModel) {
    val context = LocalContext.current
    var denied by remember { mutableStateOf(false) }
    val request = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions(),
    ) { grants ->
        denied = grants[Manifest.permission.READ_PHONE_STATE] != true
        viewModel.refreshSims()
    }
    when {
        !state.phonePermission -> {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("Sending SIM", modifier = Modifier.weight(1f))
                if (denied) {
                    TextButton(onClick = {
                        context.startActivity(
                            Intent(
                                Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                                Uri.fromParts("package", context.packageName, null),
                            )
                        )
                    }) {
                        Text("Open system settings")
                    }
                }
                TextButton(onClick = { request.launch(SmsSim.PERMISSIONS) }) {
                    Text("Allow access")
                }
            }
            Text(
                "allow phone access to pick which SIM sends",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
        }
        state.sims.size < 2 -> Text(
            if (state.sims.isEmpty()) {
                "Sending SIM — no active SIM; the platform default sends"
            } else {
                "Sending SIM — one active SIM; the platform default sends"
            },
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        else -> {
            val options = listOf(
                SimSubscription(SmsSim.DEFAULT_SUBSCRIPTION_ID, "Default SIM")
            ) + state.sims
            Dropdown(
                label = "Sending SIM",
                options = options,
                selected = options.firstOrNull { it.subscriptionId == state.simSelection },
                optionLabel = { it.label },
                onSelect = { viewModel.setSim(it.subscriptionId) },
                modifier = Modifier.fillMaxWidth(),
            )
        }
    }
}

/**
 * The replies' read-aloud language: Auto/system plus every language
 * with at least one usable voice installed — a language with no voice
 * cannot be picked by construction.
 */
@Composable
private fun SpeechLanguage(state: SmsSettingsState, viewModel: SmsSettingsViewModel) {
    val options = listOf(SpeechLang(null)) + state.speechLanguages.map(::SpeechLang)
    Dropdown(
        label = "Speech language",
        options = options,
        selected = options.firstOrNull { it.locale?.language == state.ttsLanguage }
            // A stored pick whose voice vanished (or voices still
            // loading) still shows its language, not a blank field.
            ?: state.ttsLanguage.takeIf { it.isNotBlank() }?.let { SpeechLang(Locale(it)) }
            ?: options.first(),
        optionLabel = { it.locale?.displayName ?: "Auto / system" },
        onSelect = { viewModel.setTtsLanguage(it.locale?.language.orEmpty()) },
        modifier = Modifier.fillMaxWidth(),
    )
    Text(
        "The language replies are read aloud in — Auto follows each reply's own language.",
        style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
}

/** A speech-language option — a null [locale] is the Auto/system pick. */
private data class SpeechLang(val locale: Locale?)

/** The armed two-tap reset — the same pattern the conversation delete uses. */
@Composable
private fun ClearHistoryRow(viewModel: SmsSettingsViewModel) {
    var armed by remember { mutableStateOf(false) }
    LaunchedEffect(armed) {
        if (armed) {
            delay(4_000)
            armed = false
        }
    }
    Row(verticalAlignment = Alignment.CenterVertically) {
        Text("Clear SMS history", modifier = Modifier.weight(1f))
        Tip(
            if (armed) {
                "Confirm - Tap again to wipe the local SMS thread and start a fresh session"
            } else {
                "Clear history - Wipe the local thread; the next send is a first-session config sync"
            }
        ) {
            IconButton(onClick = {
                if (armed) {
                    armed = false
                    viewModel.clearHistory()
                } else {
                    armed = true
                }
            }) {
                Icon(
                    Icons.Outlined.Delete,
                    contentDescription = "Clear SMS history",
                    tint = if (armed) {
                        MaterialTheme.colorScheme.error
                    } else {
                        MaterialTheme.colorScheme.onSurfaceVariant
                    },
                )
            }
        }
    }
}

/** The record button's speech-to-text: engine, languages and mic source (per engine). */
@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun SttSection(state: SmsSettingsState, viewModel: SmsSettingsViewModel) {
    // Section open and every engine switch (re)load the offer into the chips.
    LaunchedEffect(state.sttEngine) { viewModel.loadLanguageOptions() }
    Dropdown(
        label = "Engine",
        options = EngineKind.entries,
        selected = state.sttEngine,
        optionLabel = { it.title },
        onSelect = viewModel::setEngine,
        modifier = Modifier.fillMaxWidth(),
    )
    Text("Languages", style = MaterialTheme.typography.bodyMedium)
    if (state.languagesLoading && state.languageOptions.isEmpty()) {
        Text(
            "checking…",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
    }
    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        state.languageOptions.forEach { lang ->
            FilterChip(
                selected = lang.tag in state.languages,
                onClick = { viewModel.toggleLanguage(lang.tag) },
                label = { Text(languageChipLabel(lang.tag) + statusSuffix(lang.status)) },
            )
        }
        // Saved tags the engine doesn't list still render — nothing is silently dropped.
        unlistedTags(state.languageOptions, state.languages).forEach { tag ->
            FilterChip(
                selected = true,
                onClick = { viewModel.toggleLanguage(tag) },
                label = { Text(languageChipLabel(tag) + " · custom") },
            )
        }
    }
    if (!state.supportsLanguageDetection) {
        Text(
            "Only the first selected language is used — this engine doesn't detect among several.",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
    }
    ManualTagEntry(viewModel)
    Dropdown(
        label = "Source",
        options = listOf(SourceKind.PHONE_MIC, SourceKind.HEADSET_MIC),
        selected = state.source,
        optionLabel = { it.label },
        onSelect = viewModel::setSource,
        modifier = Modifier.fillMaxWidth(),
    )
    Text(
        "Recognized text lands in the composer, editable before send — while the field is up; hands-free or a hidden composer send it straight away.",
        style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
}

/** The collapsed free-text path for tags the engine doesn't offer — an edge-case escape hatch. */
@Composable
private fun ManualTagEntry(viewModel: SmsSettingsViewModel) {
    var adding by rememberSaveable { mutableStateOf(false) }
    var tag by rememberSaveable { mutableStateOf("") }
    fun add() {
        viewModel.addLanguages(tag)
        tag = ""
    }
    if (!adding) {
        TextButton(onClick = { adding = true }) { Text("Add a tag manually") }
    } else {
        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(
                value = tag,
                onValueChange = { tag = it },
                label = { Text("Language tag") },
                placeholder = { Text("es-AR") },
                singleLine = true,
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Ascii,
                    autoCorrectEnabled = false,
                    imeAction = ImeAction.Done,
                ),
                keyboardActions = KeyboardActions(onDone = { add() }),
                modifier = Modifier.weight(1f),
            )
            TextButton(onClick = { add(); adding = false }) { Text("Add") }
        }
    }
}

/** A chip tap toggles [tag]; picks keep tap order so the first stays the take's primary language. */
internal fun toggleTag(selected: List<String>, tag: String): List<String> =
    if (tag in selected) selected - tag else selected + tag

/** Saved tags the engine doesn't list — still rendered as selected "custom" chips. */
internal fun unlistedTags(options: List<LanguageInfo>, selected: List<String>): List<String> =
    selected.filter { sel -> options.none { it.tag == sel } }

/** `displayName (tag)` — falls back to the bare tag when the locale can't name it. */
internal fun languageChipLabel(tag: String): String {
    val name = Locale.forLanguageTag(tag).displayName
    return if (name.isBlank() || name.equals(tag, ignoreCase = true)) tag else "$name ($tag)"
}

/** The status shown next to the label — installed stays quiet, the rest name themselves. */
private fun statusSuffix(status: LanguageStatus): String =
    if (status == LanguageStatus.INSTALLED) "" else " · ${status.label}"

