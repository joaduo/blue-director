package com.bluesms.android;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONException;

import java.util.Collections;
import java.util.List;

/**
 * The active sender allowlist — owned and pushed by Blue SMS Client via
 * `config` messages; the app holds no local sender config of its own.
 * Persisted so {@link SmsReceiver} can filter before the service is up.
 */
public final class Allowlist {

    private static final String PREFS = "blue_sms";
    private static final String KEY = "allowlist_json";

    /** Until the client pushes a list, forward nothing upstream. */
    private static volatile List<String> patterns = Collections.emptyList();
    private static SharedPreferences prefs;

    private Allowlist() {}

    public static synchronized void init(Context ctx) {
        if (prefs == null && ctx != null) {
            prefs = ctx.getApplicationContext()
                    .getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            try {
                JSONArray arr = new JSONArray(prefs.getString(KEY, "[]"));
                patterns = Glob.parseJson(arr);
            } catch (JSONException e) {
                patterns = Collections.emptyList();
            }
        }
    }

    public static boolean matches(String sender) {
        return Glob.matches(patterns, sender);
    }

    public static List<String> patterns() {
        return patterns;
    }

    public static synchronized void replace(Context ctx, List<String> next) {
        patterns = next == null
                ? Collections.<String>emptyList()
                : Collections.unmodifiableList(next);
        init(ctx);
        if (prefs != null) {
            prefs.edit().putString(KEY, new JSONArray(next).toString()).apply();
        }
    }
}
