package com.bluesmart.recorder

import android.content.SharedPreferences

/** An in-memory [SharedPreferences]: the unit-test seam of prefs classes. */
class FakeSharedPreferences : SharedPreferences {

    private val map = HashMap<String, Any?>()
    private val listeners = LinkedHashSet<SharedPreferences.OnSharedPreferenceChangeListener>()

    override fun getAll(): MutableMap<String, *> = HashMap(map)
    override fun getString(key: String, defValue: String?): String? = map[key] as? String ?: defValue
    @Suppress("UNCHECKED_CAST")
    override fun getStringSet(key: String, defValues: Set<String>?): Set<String>? =
        map[key] as? Set<String> ?: defValues
    override fun getInt(key: String, defValue: Int): Int = map[key] as? Int ?: defValue
    override fun getLong(key: String, defValue: Long): Long = map[key] as? Long ?: defValue
    override fun getFloat(key: String, defValue: Float): Float = map[key] as? Float ?: defValue
    override fun getBoolean(key: String, defValue: Boolean): Boolean = map[key] as? Boolean ?: defValue
    override fun contains(key: String): Boolean = map.containsKey(key)
    override fun edit(): SharedPreferences.Editor = Editor()
    override fun registerOnSharedPreferenceChangeListener(
        listener: SharedPreferences.OnSharedPreferenceChangeListener,
    ) {
        listeners += listener
    }
    override fun unregisterOnSharedPreferenceChangeListener(
        listener: SharedPreferences.OnSharedPreferenceChangeListener,
    ) {
        listeners -= listener
    }

    private inner class Editor : SharedPreferences.Editor {
        private val writes = LinkedHashMap<String, Any?>()
        private val removals = LinkedHashSet<String>()
        private var cleared = false

        override fun putString(key: String, value: String?) = apply { writes[key] = value }
        override fun putStringSet(key: String, values: Set<String>?) = apply { writes[key] = values }
        override fun putInt(key: String, value: Int) = apply { writes[key] = value }
        override fun putLong(key: String, value: Long) = apply { writes[key] = value }
        override fun putFloat(key: String, value: Float) = apply { writes[key] = value }
        override fun putBoolean(key: String, value: Boolean) = apply { writes[key] = value }
        override fun remove(key: String) = apply { removals += key }
        override fun clear() = apply { cleared = true }
        override fun commit(): Boolean {
            apply()
            return true
        }

        override fun apply() {
            if (cleared) map.clear()
            removals.forEach { map -= it }
            writes.forEach { (key, value) ->
                map[key] = value
                listeners.forEach { it.onSharedPreferenceChanged(this@FakeSharedPreferences, key) }
            }
        }
    }
}
