package com.bluesms.android;

import android.app.Notification;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.os.IBinder;
import android.os.PowerManager;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.SocketTimeoutException;
import java.nio.charset.Charset;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

/**
 * Foreground link to Blue SMS Client: one bidirectional TCP socket,
 * newline-delimited JSON. The app is the connecting side; auto-reconnect
 * with backoff plus a heartbeat keep the link alive on a phone that must
 * never doze it.
 *
 * Pass-through by design: raw payload bytes move untouched — codecs,
 * policies and commands all live server-side.
 */
public class GatewayService extends Service {

    public static final String ACTION_LINK_STATUS =
            "com.bluesms.android.LINK_STATUS";
    public static final String ACTION_SETTINGS_CHANGED =
            "com.bluesms.android.SETTINGS_CHANGED";
    public static final String ACTION_SMS_CHANGED =
            "com.bluesms.android.SMS_CHANGED";
    public static final String EXTRA_STATE = "state";

    public static final int DOWN = 0;
    public static final int CONNECTING = 1;
    public static final int CONNECTED = 2;

    private static final String PREFS = "blue_sms";
    private static final String KEY_HOST = "gateway_host";
    private static final String KEY_PORT = "gateway_port";
    private static final String KEY_RETRY_COUNT = "retry_count";
    private static final String KEY_RETRY_INTERVAL_S = "retry_interval_s";
    // The host carries `adb reverse tcp:8013 tcp:<env port>` (the
    // `bsec android` supervisor), so the fixed device-side default
    // reaches the serving env with zero config on a fresh install.
    private static final String DEFAULT_HOST = "127.0.0.1";
    private static final int DEFAULT_PORT = 8013;
    // Outbound retry policy (Settings): retries after the first
    // attempt and the delay between them.
    static final int DEFAULT_RETRY_COUNT = 3;
    static final int DEFAULT_RETRY_INTERVAL_S = 30;
    static final int MAX_RETRY_COUNT = 10;
    static final int MAX_RETRY_INTERVAL_S = 3600;

    private static final int NOTIF_ID = 1;
    private static final int CONNECT_TIMEOUT_MS = 10_000;
    private static final int READ_TIMEOUT_MS = 30_000;
    private static final long PING_INTERVAL_MS = 25_000;
    private static final long DEAD_AFTER_MS = 75_000;
    private static final long BACKOFF_MIN_MS = 2_000;
    private static final long BACKOFF_MAX_MS = 60_000;
    // StandardCharsets is API 19+ — Charset.forName works on API 15.
    private static final Charset UTF8 = Charset.forName("UTF-8");

    private static final LinkedBlockingQueue<JSONObject> outbound =
            new LinkedBlockingQueue<>();
    private static volatile int status = DOWN;
    private static volatile GatewayService instance;

    private PowerManager.WakeLock wakeLock;
    private SmsSendManager sendManager;
    private volatile boolean running;
    private volatile Socket socket;
    private volatile OutputStream out;
    private volatile long lastRx;
    private Thread connThread;
    private Thread writerThread;

    // ---------------------------------------------------------------- API

    /** Queues a JSON message for the wire; safe from any thread. */
    public static void enqueue(JSONObject msg) {
        outbound.offer(msg);
    }

    public static void enqueueSmsIn(String from, byte[] payload, long tsMs,
                                    int sim) {
        try {
            enqueue(MessageProto.smsIn(from, payload, tsMs, sim));
        } catch (JSONException e) {
            AppLog.e("failed to build sms_in: " + e);
        }
    }

    public static void ensureRunning(Context ctx) {
        ctx.startService(new Intent(ctx, GatewayService.class));
    }

    public static int getStatus() {
        return status;
    }

    public static String statusName(int s) {
        switch (s) {
            case CONNECTED: return "connected";
            case CONNECTING: return "reconnecting";
            default: return "down";
        }
    }

    public static String host(Context ctx) {
        return prefs(ctx).getString(KEY_HOST, DEFAULT_HOST);
    }

    public static int port(Context ctx) {
        return prefs(ctx).getInt(KEY_PORT, DEFAULT_PORT);
    }

    public static void saveAddress(Context ctx, String host, int port) {
        prefs(ctx).edit().putString(KEY_HOST, host).putInt(KEY_PORT, port).apply();
        ctx.sendBroadcast(new Intent(ACTION_SETTINGS_CHANGED));
    }

    /** Retries after the first send attempt (0–{@link #MAX_RETRY_COUNT}). */
    public static int retryCount(Context ctx) {
        int v = prefs(ctx).getInt(KEY_RETRY_COUNT, DEFAULT_RETRY_COUNT);
        return Math.max(0, Math.min(v, MAX_RETRY_COUNT));
    }

    /** Delay between send attempts (1–{@link #MAX_RETRY_INTERVAL_S} s). */
    public static int retryIntervalS(Context ctx) {
        int v = prefs(ctx).getInt(
                KEY_RETRY_INTERVAL_S, DEFAULT_RETRY_INTERVAL_S);
        return Math.max(1, Math.min(v, MAX_RETRY_INTERVAL_S));
    }

    /**
     * The retry settings apply to newly scheduled sends immediately —
     * deliberately no {@link #ACTION_SETTINGS_CHANGED}: that broadcast
     * is the reconnect kick, and a retry edit must not drop the link.
     */
    public static void saveRetrySettings(Context ctx, int count,
                                         int intervalS) {
        prefs(ctx).edit()
                .putInt(KEY_RETRY_COUNT, count)
                .putInt(KEY_RETRY_INTERVAL_S, intervalS)
                .apply();
    }

    private static SharedPreferences prefs(Context ctx) {
        return ctx.getApplicationContext()
                .getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    // -------------------------------------------------------- lifecycle

    private final BroadcastReceiver settingsReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context ctx, Intent i) {
            AppLog.i("settings changed — reconnecting");
            closeSocket();
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        instance = this;
        AppLog.init(this);
        Allowlist.init(this);
        sendManager = new SmsSendManager(this);

        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "bluesms:link");
        wakeLock.setReferenceCounted(false);
        wakeLock.acquire();

        registerReceiver(settingsReceiver,
                new IntentFilter(ACTION_SETTINGS_CHANGED));

        startForeground(NOTIF_ID, buildNotification());
        running = true;
        connThread = new Thread(this::connectLoop, "gw-conn");
        connThread.start();
        AppLog.i("gateway service started");
    }

    @Override
    public int onStartCommand(Intent i, int flags, int startId) {
        return START_STICKY;
    }

    @Override
    public IBinder onBind(Intent i) {
        return null;
    }

    @Override
    public void onDestroy() {
        running = false;
        if (sendManager != null) {
            sendManager.shutdown();
            sendManager = null;
        }
        closeSocket();
        if (connThread != null) connThread.interrupt();
        try {
            unregisterReceiver(settingsReceiver);
        } catch (IllegalArgumentException ignore) {
        }
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        instance = null;
        setStatus(DOWN);
        AppLog.i("gateway service stopped");
        super.onDestroy();
    }

    // -------------------------------------------------------- connection

    private void connectLoop() {
        long backoff = BACKOFF_MIN_MS;
        while (running) {
            String host = host(this);
            if (host.isEmpty()) {
                setStatus(DOWN);
                sleepUninterruptibly(2_000);
                continue;
            }
            setStatus(CONNECTING);
            try {
                runSession(host, port(this));
                backoff = BACKOFF_MIN_MS;
            } catch (Exception e) {
                AppLog.i("link down: " + e.getMessage());
            } finally {
                closeSocket();
                if (running) setStatus(CONNECTING);
            }
            sleepUninterruptibly(backoff);
            backoff = Math.min(backoff * 2, BACKOFF_MAX_MS);
        }
    }

    /** One connected session: hello, writer, reader loop until the link dies. */
    private void runSession(String host, int port) throws IOException {
        Socket s = new Socket();
        s.connect(new InetSocketAddress(host, port), CONNECT_TIMEOUT_MS);
        s.setSoTimeout(READ_TIMEOUT_MS);
        s.setTcpNoDelay(true);
        socket = s;
        out = s.getOutputStream();
        lastRx = System.currentTimeMillis();
        setStatus(CONNECTED);
        AppLog.i("link up: " + host + ":" + port);

        writerThread = new Thread(this::writerLoop, "gw-writer");
        writerThread.start();
        sendRaw(MessageProto.safeHello(versionName()));

        BufferedReader in = new BufferedReader(
                new InputStreamReader(s.getInputStream(), UTF8));
        try {
            while (running) {
                String line;
                try {
                    line = in.readLine();
                } catch (SocketTimeoutException toe) {
                    if (System.currentTimeMillis() - lastRx > DEAD_AFTER_MS) {
                        throw new IOException("heartbeat lost");
                    }
                    continue;
                }
                if (line == null) throw new IOException("socket closed by peer");
                lastRx = System.currentTimeMillis();
                if (line.trim().isEmpty()) continue;
                handle(line);
            }
        } finally {
            if (writerThread != null) writerThread.interrupt();
        }
    }

    private void writerLoop() {
        try {
            while (running && socket != null && !socket.isClosed()) {
                JSONObject msg = outbound.poll(PING_INTERVAL_MS, TimeUnit.MILLISECONDS);
                if (msg == null) {
                    msg = MessageProto.ping();
                }
                sendRaw(msg);
            }
        } catch (InterruptedException ignore) {
        }
    }

    private synchronized void sendRaw(JSONObject msg) {
        OutputStream o = out;
        if (o == null) return;
        try {
            o.write((msg.toString() + "\n").getBytes(UTF8));
            o.flush();
        } catch (IOException e) {
            AppLog.e("send failed: " + e.getMessage());
            closeSocket();
        }
    }

    private void handle(String line) {
        JSONObject msg;
        try {
            msg = new JSONObject(line);
        } catch (JSONException e) {
            AppLog.e("bad JSON from gateway: " + abbreviate(line));
            return;
        }
        switch (MessageProto.type(msg)) {
            case MessageProto.CONFIG:
                List<String> next = MessageProto.configAllowlist(msg);
                if (next != null) {
                    Allowlist.replace(this, new ArrayList<>(next));
                    AppLog.i("allowlist updated: " + next);
                }
                break;
            case MessageProto.SMS_OUT:
                onSmsOut(msg);
                break;
            case MessageProto.PONG:
                break;
            default:
                AppLog.d("unhandled gateway message: " + abbreviate(line));
        }
    }

    private void onSmsOut(JSONObject msg) {
        // `id` is optional on decode — a legacy client sends none and
        // the resulting status frames simply carry no id either.
        String id = msg.optString("id", "");
        String to = msg.optString("to", "");
        String b64 = msg.optString("payload_b64", "");
        int sim = msg.optInt("sim", -1);
        String text;
        try {
            byte[] payload = android.util.Base64.decode(
                    b64, android.util.Base64.DEFAULT);
            text = new String(payload, UTF8);
        } catch (Exception e) {
            AppLog.e("sms_out " + (id.isEmpty() ? "" : id + " ")
                    + "to " + to + " undecodable: " + e.getMessage());
            try {
                enqueue(MessageProto.deliveryStatus(
                        id, to, false, MessageProto.STATE_FAILED, 0,
                        1 + retryCount(this), null,
                        SmsError.EXCEPTION, null));
            } catch (JSONException je) {
                AppLog.e("failed to build failed status: " + je);
            }
            return;
        }
        if (sendManager != null) {
            sendManager.send(id, to, text, sim);
        }
    }

    private void closeSocket() {
        Socket s = socket;
        socket = null;
        out = null;
        if (s != null) {
            try {
                s.close();
            } catch (IOException ignore) {
            }
        }
    }

    // -------------------------------------------------------- misc

    private Notification buildNotification() {
        Intent open = new Intent(this, MainActivity.class);
        PendingIntent pi = PendingIntent.getActivity(this, 0, open,
                PendingIntent.FLAG_IMMUTABLE);
        return new Notification.Builder(this)
                .setContentTitle(getString(R.string.app_name))
                .setContentText("Link to Blue SMS Client")
                .setSmallIcon(R.drawable.ic_launcher)
                .setContentIntent(pi)
                .setOngoing(true)
                .getNotification();
    }

    private String versionName() {
        try {
            return getPackageManager()
                    .getPackageInfo(getPackageName(), 0).versionName;
        } catch (Exception e) {
            return "?";
        }
    }

    private void setStatus(int s) {
        if (status == s) return;
        status = s;
        sendBroadcast(new Intent(ACTION_LINK_STATUS)
                .putExtra(EXTRA_STATE, s));
    }

    private void sleepUninterruptibly(long ms) {
        try {
            Thread.sleep(ms);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private static String abbreviate(String s) {
        return s.length() > 200 ? s.substring(0, 200) + "…" : s;
    }
}
