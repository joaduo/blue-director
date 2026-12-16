package com.bluesmart.recorder.blue

import com.bluesmart.recorder.BuildConfig

/**
 * Server environment in use: "dev" or "beta". Each has its own URL.
 * Until the user picks one, the build flavor decides (dev app → dev stack).
 */
var BluePrefs.env: String
    get() = prefs.getString(BluePrefs.KEY_ENV, null)?.takeIf { it in BluePrefs.ENVS }
        ?: BuildConfig.DEFAULT_ENV.takeIf { it in BluePrefs.ENVS } ?: BluePrefs.ENVS.first()
    set(value) = prefs.edit().putString(BluePrefs.KEY_ENV, value).apply()

/** What the user typed as the server URL of [env]; the default until they change it. */
fun BluePrefs.serverUrl(env: String): String =
    prefs.getString(BluePrefs.KEY_SERVER_URL + env, null) ?: BluePrefs.DEFAULT_SERVER_URLS[env].orEmpty()

fun BluePrefs.setServerUrl(env: String, url: String) {
    prefs.edit().putString(BluePrefs.KEY_SERVER_URL + env, url.trim()).apply()
}

/**
 * Base URL of the current env, e.g. "https://host:8443"; blank when unset.
 * The web client is at the base, the voice server under /voice and the
 * secretary under /agent.
 */
val BluePrefs.baseUrl: String get() = Http.normalizeBase(serverUrl(env))

/** Client username of [env]; blank = unset. */
fun BluePrefs.authUser(env: String): String =
    prefs.getString(BluePrefs.KEY_AUTH_USER + env, null).orEmpty()

/**
 * Stored on-wire credential (H1) of [env]; blank = unset. Only the
 * hash is persisted — the typed password lives in app memory, so
 * it is visible again only until the process dies.
 */
fun BluePrefs.authCredential(env: String): String =
    prefs.getString(BluePrefs.KEY_AUTH_CRED + env, null).orEmpty()

/**
 * Stores the username of [env]; a name change drops the stored
 * credential — H1 binds the username, so it must be re-derived.
 */
fun BluePrefs.setAuthUser(env: String, user: String) {
    val name = user.trim()
    if (name != authUser(env)) {
        prefs.edit().remove(BluePrefs.KEY_AUTH_CRED + env).apply()
    }
    prefs.edit().putString(BluePrefs.KEY_AUTH_USER + env, name).apply()
}

/**
 * Stores the client credentials of [env]: keeps [user] plus the
 * derived H1 of [password]. Blank user or password drops the
 * stored credential.
 */
fun BluePrefs.setAuth(env: String, user: String, password: String) {
    val name = user.trim()
    val edit = prefs.edit().putString(BluePrefs.KEY_AUTH_USER + env, name)
    if (name.isEmpty() || password.isEmpty()) {
        edit.remove(BluePrefs.KEY_AUTH_CRED + env)
    } else {
        edit.putString(BluePrefs.KEY_AUTH_CRED + env, ClientAuth.h1(name, password))
    }
    edit.apply()
}

/** `Authorization` header value for the current env, or null. */
fun BluePrefs.authHeader(): String? =
    authUser(env).takeIf { it.isNotEmpty() && authCredential(env).isNotEmpty() }
        ?.let { ClientAuth.basic(it, authCredential(env)) }

/**
 * Secretary agent last picked for a new conversation (the conversations
 * dropdown's tune-icon dialog); null = the server's default.
 */
var BluePrefs.secretaryAgent: String?
    get() = prefs.getString(BluePrefs.KEY_SECRETARY_AGENT, null)
    set(value) = prefs.edit().putString(BluePrefs.KEY_SECRETARY_AGENT, value).apply()

/** Model last picked alongside [secretaryAgent]; null = the agent's default. */
var BluePrefs.secretaryModel: String?
    get() = prefs.getString(BluePrefs.KEY_SECRETARY_MODEL, null)
    set(value) = prefs.edit().putString(BluePrefs.KEY_SECRETARY_MODEL, value).apply()

/**
 * The conversation the phone is pinned to in [env] (decoupled focus,
 * docs/reference/event-bus.md); null = coupled — follow the server-current one.
 * Per env: a ref only means something on the server that issued it.
 */
fun BluePrefs.focusRef(env: String): String? =
    prefs.getString(BluePrefs.KEY_FOCUS + env, null)?.ifBlank { null }

fun BluePrefs.setFocusRef(env: String, ref: String?) {
    val edit = prefs.edit()
    if (ref.isNullOrBlank()) edit.remove(BluePrefs.KEY_FOCUS + env) else edit.putString(BluePrefs.KEY_FOCUS + env, ref)
    edit.apply()
}

/** Backend last picked for a dispatch to [project]; null = the server's default. */
fun BluePrefs.dispatchBackend(project: String): String? =
    prefs.getString(BluePrefs.KEY_DISPATCH_BACKEND + project, null)

fun BluePrefs.setDispatchBackend(project: String, backend: String) {
    prefs.edit().putString(BluePrefs.KEY_DISPATCH_BACKEND + project, backend).apply()
}
