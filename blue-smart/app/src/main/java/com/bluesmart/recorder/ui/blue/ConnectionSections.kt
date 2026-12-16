package com.bluesmart.recorder.ui.blue

import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Lock
import androidx.compose.material.icons.outlined.Refresh
import androidx.compose.material.icons.outlined.Visibility
import androidx.compose.material.icons.outlined.VisibilityOff
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.SegmentedButton
import androidx.compose.material3.SegmentedButtonDefaults
import androidx.compose.material3.SingleChoiceSegmentedButtonRow
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.blue.ServerCheck
import com.bluesmart.recorder.ui.components.Tip

/**
 * The shared bodies of the Connection screen's sections — the screen wraps
 * each in a collapsible card, the Blue view's quick settings renders the
 * pinned ones expanded. Sections of other screens render nothing here.
 */
@Composable
fun ConnectionSectionBody(section: QuickSection, viewModel: BlueConnectionViewModel = viewModel()) {
    val state by viewModel.state.collectAsStateWithLifecycle()
    // The Connection screen and quick settings each hold their own instance.
    LifecycleResumeEffect(Unit) {
        viewModel.refresh()
        onPauseOrDispose { }
    }
    when (section) {
        QuickSection.ENVIRONMENT -> EnvironmentSection(state, viewModel)
        QuickSection.CREDENTIALS -> CredentialsSection(state, viewModel)
        else -> Unit
    }
}

/** The active env picker with its health right below: what the last check found, and a re-check button. */
@Composable
private fun EnvironmentSection(state: BlueConnectionState, viewModel: BlueConnectionViewModel) {
    SingleChoiceSegmentedButtonRow(modifier = Modifier.fillMaxWidth()) {
        BluePrefs.ENVS.forEachIndexed { index, env ->
            SegmentedButton(
                selected = state.env == env,
                onClick = { viewModel.setEnv(env) },
                shape = SegmentedButtonDefaults.itemShape(index, BluePrefs.ENVS.size),
            ) {
                Text(env)
            }
        }
    }
    ServerStatus(state, viewModel)
}

/** The active env's health: what the last check found, and a re-check button. */
@Composable
private fun ServerStatus(state: BlueConnectionState, viewModel: BlueConnectionViewModel) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        val check = state.check
        Text(
            "${state.env}: ${checkText(check)}",
            style = MaterialTheme.typography.bodyMedium,
            color = if (check != null && (check.error != null || check.agent == false)) {
                MaterialTheme.colorScheme.error
            } else {
                MaterialTheme.colorScheme.onSurfaceVariant
            },
            modifier = Modifier.weight(1f),
        )
        if (state.checking) {
            CircularProgressIndicator(strokeWidth = 2.dp, modifier = Modifier.padding(12.dp).size(24.dp))
        } else {
            Tip("Check - Asks the secretary (and the optional voice satellite) whether they are up") {
                IconButton(onClick = viewModel::checkServer) {
                    Icon(Icons.Outlined.Refresh, contentDescription = "Check server")
                }
            }
        }
    }
}

/** Every env's server URL and credentials side by side, plus the credentials note. */
@Composable
private fun CredentialsSection(state: BlueConnectionState, viewModel: BlueConnectionViewModel) {
    // Every env's server + credentials at once: each block saves to
    // its own env, whichever one is active.
    BluePrefs.ENVS.forEach { env ->
        EnvBlock(
            env = env,
            active = env == state.env,
            settings = state.envs[env] ?: EnvSettings(),
            onServerUrl = { viewModel.setServerUrl(env, it) },
            onUser = { viewModel.setAuthUser(env, it) },
            onPassword = { viewModel.setAuthPassword(env, it) },
        )
    }
    Text(
        "Client credentials for the server's auth gate. Only their hash leaves the phone — the password itself stays in memory until the app closes.",
        style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
}

/** Server URL, username and password of one env — saved to that env's own keys. */
@Composable
private fun EnvBlock(
    env: String,
    active: Boolean,
    settings: EnvSettings,
    onServerUrl: (String) -> Unit,
    onUser: (String) -> Unit,
    onPassword: (String) -> Unit,
) {
    Text(
        if (active) "$env · active" else env,
        style = MaterialTheme.typography.labelLarge,
        color = if (active) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurfaceVariant,
    )
    OutlinedTextField(
        value = settings.serverUrl,
        onValueChange = onServerUrl,
        label = { Text("Server URL ($env)") },
        singleLine = true,
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri, autoCorrectEnabled = false),
        modifier = Modifier.fillMaxWidth(),
    )
    OutlinedTextField(
        value = settings.authUser,
        onValueChange = onUser,
        label = { Text("Username ($env)") },
        singleLine = true,
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Text, autoCorrectEnabled = false),
        modifier = Modifier.fillMaxWidth(),
    )
    var showPassword by remember { mutableStateOf(false) }
    // The typed password lives in memory; once only its hash is
    // stored, the field shows a "set" placeholder instead — typing
    // again brings back the editable field + the visibility toggle.
    val savedPlaceholder = settings.authSaved && settings.authPassword.isEmpty()
    OutlinedTextField(
        value = settings.authPassword,
        onValueChange = onPassword,
        label = { Text("Password ($env)") },
        placeholder = { if (savedPlaceholder) Text("password set") },
        singleLine = true,
        visualTransformation =
            if (showPassword) VisualTransformation.None
            else PasswordVisualTransformation(),
        trailingIcon = {
            when {
                settings.authPassword.isNotEmpty() -> Tip(
                    if (showPassword) "Hide password"
                    else "Show password"
                ) {
                    IconButton(onClick = { showPassword = !showPassword }) {
                        Icon(
                            if (showPassword) Icons.Outlined.VisibilityOff
                            else Icons.Outlined.Visibility,
                            contentDescription =
                                if (showPassword) "Hide password"
                                else "Show password",
                        )
                    }
                }
                settings.authSaved -> Tip(
                    "Password saved — its hash is stored; the text itself stays in memory only until the app closes"
                ) {
                    Icon(
                        Icons.Outlined.Lock,
                        contentDescription = "Password saved",
                        tint = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
            }
        },
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password, autoCorrectEnabled = false),
        modifier = Modifier.fillMaxWidth(),
    )
}

/** "agent ✓ · voice ✓ · auth ✓" — the voice satellite is optional:
 * absent shows "off", not an error — or the reason the server could
 * not be reached. */
@Composable
private fun checkText(check: ServerCheck?): String {
    if (check == null) return "not checked"
    check.error?.let { return stringResource(it.label) }
    fun mark(up: Boolean?) = if (up == true) "✓" else "✗"
    var text = "agent ${mark(check.agent)} · voice ${if (check.voice == true) "✓" else "off"}"
    check.auth?.let { text += " · auth ${mark(it)}" }
    return text
}
