package com.bluesms.android;

import android.content.Context;
import android.content.SharedPreferences;
import android.util.Log;

import java.util.ArrayList;
import java.util.List;

/**
 * In-app log ring buffer with a persisted level
 * (debug / info / error / critical / off). Its purpose is observing real
 * SMS sender formats on the target handset — at debug every inbound SMS is
 * logged with full detail. Entries also go to logcat.
 */
public final class AppLog {

    public static final int DEBUG = 0;
    public static final int INFO = 1;
    public static final int ERROR = 2;
    public static final int CRITICAL = 3;
    public static final int OFF = 4;

    public static final String[] LEVEL_NAMES =
            {"debug", "info", "error", "critical", "off"};

    private static final String TAG = "BlueSms";
    private static final String PREFS = "blue_sms";
    private static final String KEY_LEVEL = "log_level";
    private static final int CAPACITY = 500;

    public static final class Entry {
        public final long ts;
        public final int level;
        public final String message;

        Entry(long ts, int level, String message) {
            this.ts = ts;
            this.level = level;
            this.message = message;
        }

        @Override
        public String toString() {
            return String.format("%tT %s %s",
                    ts, LEVEL_NAMES[level], message);
        }
    }

    public interface Listener {
        void onNewEntry(Entry e);
    }

    private static final List<Entry> buffer = new ArrayList<>(CAPACITY);
    private static final List<Listener> listeners = new ArrayList<>();
    private static volatile int level = INFO;
    private static SharedPreferences prefs;

    private AppLog() {}

    public static synchronized void init(Context ctx) {
        if (prefs == null && ctx != null) {
            prefs = ctx.getApplicationContext()
                    .getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            level = prefs.getInt(KEY_LEVEL, INFO);
        }
    }

    public static int getLevel() {
        return level;
    }

    public static synchronized void setLevel(Context ctx, int newLevel) {
        level = newLevel;
        init(ctx);
        if (prefs != null) prefs.edit().putInt(KEY_LEVEL, newLevel).apply();
    }

    public static void d(String msg) { log(DEBUG, msg); }
    public static void i(String msg) { log(INFO, msg); }
    public static void e(String msg) { log(ERROR, msg); }
    public static void c(String msg) { log(CRITICAL, msg); }

    public static synchronized void log(int lvl, String msg) {
        if (lvl < level || level == OFF) return;
        Entry e = new Entry(System.currentTimeMillis(), lvl, msg);
        if (buffer.size() >= CAPACITY) buffer.remove(0);
        buffer.add(e);
        Log.println(toLogcatPriority(lvl), TAG, msg);
        for (Listener l : new ArrayList<>(listeners)) {
            try {
                l.onNewEntry(e);
            } catch (Throwable ignore) {
            }
        }
    }

    private static int toLogcatPriority(int lvl) {
        switch (lvl) {
            case DEBUG: return Log.DEBUG;
            case INFO: return Log.INFO;
            case ERROR: return Log.ERROR;
            default: return Log.ASSERT;
        }
    }

    public static synchronized List<Entry> entries() {
        return new ArrayList<>(buffer);
    }

    public static synchronized void clear() {
        buffer.clear();
    }

    public static synchronized void addListener(Listener l) {
        if (!listeners.contains(l)) listeners.add(l);
    }

    public static synchronized void removeListener(Listener l) {
        listeners.remove(l);
    }
}
