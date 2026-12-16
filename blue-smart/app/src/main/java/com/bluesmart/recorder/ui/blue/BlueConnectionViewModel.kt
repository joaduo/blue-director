package com.bluesmart.recorder.ui.blue

import android.app.Application
import android.content.Context
import android.content.SharedPreferences
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BlueUploader
import com.bluesmart.recorder.blue.ServerCheck
import com.bluesmart.recorder.blue.authCredential
import com.bluesmart.recorder.blue.authUser
import com.bluesmart.recorder.blue.env
import com.bluesmart.recorder.blue.serverUrl
import com.bluesmart.recorder.blue.setAuth
import com.bluesmart.recorder.blue.setAuthUser
import com.bluesmart.recorder.blue.setServerUrl
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

data class BlueConnectionState(
    /** The app's active environment — what takes, the bus and the health check use. */
    val env: String = BluePrefs.ENVS.first(),
    /**
     * Server URL + credentials of every env, editable side by side: each
     * block writes to its own env's keys, whichever env is active.
     */
    val envs: Map<String, EnvSettings> = emptyMap(),
    /** Result of the last health check for the shown URL; null until checked. */
    val check: ServerCheck? = null,
    val checking: Boolean = false,
)

/**
 * Server URL and client credentials of one env. The password lives in
 * memory only (until the process dies); storage keeps the derived H1.
 * [authSaved] marks that a credential exists so the field can show
 * "password set" instead of an editable secret.
 */
data class EnvSettings(
    val serverUrl: String = "",
    val authUser: String = "",
    val authPassword: String = "",
    val authSaved: Boolean = false,
)

class BlueConnectionViewModel(app: Application) : AndroidViewModel(app) {

    private val prefs = BluePrefs(app)
    private val uploader = BlueUploader(app)
    private var checkJob: Job? = null

    private val _state = MutableStateFlow(
        BlueConnectionState(
            env = prefs.env,
            envs = BluePrefs.ENVS.associateWith { env ->
                EnvSettings(
                    serverUrl = prefs.serverUrl(env),
                    authUser = prefs.authUser(env),
                    authSaved = prefs.authCredential(env).isNotEmpty(),
                )
            },
        )
    )
    val state: StateFlow<BlueConnectionState> = _state.asStateFlow()

    /** The active env may also change from the hands-free header. */
    private val sharedPrefs = app.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)
    private val prefsListener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
        if (key == BluePrefs.KEY_ENV && prefs.env != _state.value.env) {
            serverChanged { it.copy(env = prefs.env) }
        }
    }

    init {
        sharedPrefs.registerOnSharedPreferenceChangeListener(prefsListener)
    }

    override fun onCleared() {
        sharedPrefs.unregisterOnSharedPreferenceChangeListener(prefsListener)
        super.onCleared()
    }

    /**
     * Re-reads what another instance (the Connection screen vs quick
     * settings) may have saved meanwhile. Fields matching the store up to
     * the trim it applies keep their typed text; the in-memory password
     * stays.
     */
    fun refresh() {
        if (prefs.env != _state.value.env) serverChanged { it.copy(env = prefs.env) }
        _state.update { state ->
            state.copy(
                envs = BluePrefs.ENVS.associateWith { env ->
                    val current = state.envs[env] ?: EnvSettings()
                    current.copy(
                        serverUrl = prefs.serverUrl(env).takeIf { it != current.serverUrl.trim() } ?: current.serverUrl,
                        authUser = prefs.authUser(env).takeIf { it != current.authUser.trim() } ?: current.authUser,
                        authSaved = prefs.authCredential(env).isNotEmpty(),
                    )
                },
            )
        }
    }

    /** Makes [env] the app's active environment; nothing about the per-env fields changes. */
    fun setEnv(env: String) {
        prefs.env = env
        serverChanged { it.copy(env = env) }
        checkServer()
    }

    fun setServerUrl(env: String, url: String) {
        prefs.setServerUrl(env, url)
        if (env == _state.value.env) {
            serverChanged { it.withEnv(env) { e -> e.copy(serverUrl = url) } }
        } else {
            _state.update { it.withEnv(env) { e -> e.copy(serverUrl = url) } }
        }
    }

    /**
     * A name change drops the stored H1 (it binds the username); a
     * password still in memory is re-derived under the new name so the
     * field never shows text that is not actually saved.
     */
    fun setAuthUser(env: String, user: String) {
        val password = _state.value.envs[env]?.authPassword.orEmpty()
        if (password.isEmpty()) prefs.setAuthUser(env, user) else prefs.setAuth(env, user, password)
        authChanged(env) { it.copy(authUser = user) }
    }

    /** In-memory password; persists H1 — a blank clears the credential. */
    fun setAuthPassword(env: String, password: String) {
        prefs.setAuth(env, _state.value.envs[env]?.authUser.orEmpty(), password)
        authChanged(env) { it.copy(authPassword = password) }
    }

    /** Only a check of the active env is stale after its credentials change. */
    private fun authChanged(env: String, change: (EnvSettings) -> EnvSettings) {
        _state.update { state ->
            val next = state.withEnv(env) { change(it).copy(authSaved = prefs.authCredential(env).isNotEmpty()) }
            if (env == state.env) next.copy(check = null) else next
        }
    }

    private fun BlueConnectionState.withEnv(env: String, change: (EnvSettings) -> EnvSettings) =
        copy(envs = envs + (env to change(envs[env] ?: EnvSettings())))

    /** A check made for the previous URL says nothing about the new one. */
    private fun serverChanged(change: (BlueConnectionState) -> BlueConnectionState) {
        checkJob?.cancel()
        _state.update { change(it).copy(check = null, checking = false) }
    }

    /** Asks the secretary behind the URL (and the optional voice satellite) whether they are up. */
    fun checkServer() {
        checkJob?.cancel()
        _state.update { it.copy(checking = true, check = null) }
        checkJob = viewModelScope.launch {
            val check = uploader.check()
            _state.update { it.copy(check = check, checking = false) }
        }
    }
}
