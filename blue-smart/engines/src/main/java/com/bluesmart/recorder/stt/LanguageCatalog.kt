package com.bluesmart.recorder.stt

/**
 * Per-engine cache of `SttEngine.languages` results — asking an engine
 * for its languages can be a binder call (Android recognizers), so the
 * settings pickers query once per engine and reuse the list on switches.
 */
class LanguageCatalog(private val load: suspend (EngineKind) -> List<LanguageInfo>) {

    private val cache = mutableMapOf<EngineKind, List<LanguageInfo>>()

    /** The cached list for [kind], or null while it has never been loaded. */
    fun peek(kind: EngineKind): List<LanguageInfo>? = cache[kind]

    /** [kind]'s languages — queries once per engine, then serves the cache. */
    suspend fun options(kind: EngineKind): List<LanguageInfo> =
        cache[kind] ?: load(kind).also { cache[kind] = it }
}
