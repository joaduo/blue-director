package com.bluesms.android;

import android.app.Activity;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.telephony.SmsManager;

import org.json.JSONException;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.Map;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Outbound send manager: accepts `sms_out` work from
 * {@link GatewayService}, drives the radio send with real sent-result
 * {@link PendingIntent}s, retries failed attempts on a single-threaded
 * scheduler and reports the `retrying`/`sent`/`failed` lifecycle as
 * `ack` frames.
 *
 * A send is "sent" when the radio accepted every part
 * ({@link Activity#RESULT_OK} on all sent callbacks) — carrier
 * delivery reports are never awaited (they are carrier-dependent and
 * often never arrive). A multipart send retries the whole message when
 * any part fails: a part that actually reached the network despite a
 * lost/late callback may be duplicated — inherent to retrying
 * concatenated SMS through the public API.
 *
 * The watchdog fails an attempt when not all part callbacks arrive
 * within {@link #WATCHDOG_MS}; late callbacks for a timed-out or
 * superseded attempt are ignored. All state lives on the scheduler
 * thread, so nothing inside needs synchronization. Retry state is
 * memory-only: if the process dies mid-retry, the retry is lost.
 * Retries keep running while the TCP link is down — status frames
 * queue through {@link GatewayService#enqueue} and drain on reconnect.
 */
public class SmsSendManager {

    // Broadcast action carrying per-part send results — namespaced per
    // application id so dev/beta installs never cross-deliver.
    public static final String ACTION_SENT_SUFFIX = ".SMS_SENT";
    public static final String EXTRA_ID = "id";
    public static final String EXTRA_ATTEMPT = "attempt";
    public static final String EXTRA_PART = "part";
    public static final String EXTRA_PARTS = "parts";

    private static final long WATCHDOG_MS = 60_000;

    private static volatile SmsSendManager instance;
    private static final AtomicInteger requestSeq = new AtomicInteger(1);

    /** The live manager for {@link SmsSentReceiver} broadcasts. */
    public static SmsSendManager get() {
        return instance;
    }

    private final Context ctx;
    private final ScheduledExecutorService scheduler =
            Executors.newSingleThreadScheduledExecutor(
                    r -> new Thread(r, "sms-send"));
    // Outbound id -> send in flight. Only touched on the scheduler.
    private final Map<String, Send> inFlight = new HashMap<>();
    private int localSeq;

    private static final class Send {
        String id;          // tracking key — the client id, or localN
        String reportId;    // the wire `id` field (null for legacy peers)
        String to;
        String text;
        int sim;
        int attempt;        // current attempt, 1-based
        int maxAttempts;
        int intervalS;
        int expectedParts;
        boolean attemptDone;
        Map<Integer, Integer> partResults;
        ScheduledFuture<?> watchdog;
    }

    public SmsSendManager(Context ctx) {
        this.ctx = ctx.getApplicationContext();
        instance = this;
    }

    public void shutdown() {
        scheduler.shutdownNow();
        if (instance == this) instance = null;
    }

    /**
     * Queue one `sms_out`: `id` is the client's outbound id (empty for
     * legacy peers — status frames then carry no `id`). Marshals onto
     * the scheduler thread; safe to call from the link reader.
     */
    public void send(final String id, final String to, final String text,
                     final int sim) {
        try {
            scheduler.execute(() -> startSend(id, to, text, sim));
        } catch (RejectedExecutionException ignore) {
        }
    }

    /** A part's sent result from {@link SmsSentReceiver}. */
    public void onPartResult(final String id, final int attempt,
                             final int part, final int resultCode) {
        try {
            scheduler.execute(
                    () -> handlePartResult(id, attempt, part, resultCode));
        } catch (RejectedExecutionException ignore) {
        }
    }

    // -------------------------------------------------- scheduler thread

    private void startSend(String id, String to, String text, int sim) {
        Send s = new Send();
        s.reportId = (id == null || id.isEmpty()) ? null : id;
        s.id = s.reportId != null ? s.reportId : "local" + (++localSeq);
        s.to = to;
        s.text = text;
        s.sim = sim;
        s.maxAttempts = 1 + GatewayService.retryCount(ctx);
        s.intervalS = GatewayService.retryIntervalS(ctx);
        s.attempt = 0;
        inFlight.put(s.id, s);
        AppLog.i("sms_out " + s.id + " accepted for " + to
                + " (attempts=" + s.maxAttempts
                + " interval=" + s.intervalS + "s sim=" + sim + ")");
        startAttempt(s);
    }

    private void startAttempt(Send s) {
        s.attempt++;
        s.attemptDone = false;
        s.partResults = null;
        try {
            SmsManager sm = smsManager(s.sim);
            ArrayList<String> parts = sm.divideMessage(s.text);
            s.expectedParts = parts.size();
            armWatchdog(s, s.attempt);
            if (parts.size() > 1) {
                ArrayList<PendingIntent> sent = new ArrayList<>(parts.size());
                for (int i = 0; i < parts.size(); i++) {
                    sent.add(sentIntent(s, i, parts.size()));
                }
                sm.sendMultipartTextMessage(s.to, null, parts, sent, null);
            } else {
                sm.sendTextMessage(
                        s.to, null, s.text, sentIntent(s, 0, 1), null);
            }
            AppLog.i("sms_out " + s.id + " attempt " + s.attempt + "/"
                    + s.maxAttempts + " -> " + s.to
                    + " parts=" + parts.size());
        } catch (Exception e) {
            AppLog.e("sms_out " + s.id + " attempt " + s.attempt
                    + " threw: " + e);
            attemptFailed(s, SmsError.EXCEPTION, null);
        }
    }

    private PendingIntent sentIntent(Send s, int part, int parts) {
        Intent in = new Intent(ctx.getPackageName() + ACTION_SENT_SUFFIX)
                .setPackage(ctx.getPackageName())
                .putExtra(EXTRA_ID, s.id)
                .putExtra(EXTRA_ATTEMPT, s.attempt)
                .putExtra(EXTRA_PART, part)
                .putExtra(EXTRA_PARTS, parts);
        return PendingIntent.getBroadcast(
                ctx, requestSeq.getAndIncrement(), in,
                PendingIntent.FLAG_UPDATE_CURRENT
                        | PendingIntent.FLAG_IMMUTABLE);
    }

    private void handlePartResult(String id, int attempt, int part,
                                  int resultCode) {
        Send s = inFlight.get(id);
        if (s == null) {
            AppLog.d("sent result for unknown send " + id + " — ignored");
            return;
        }
        if (attempt != s.attempt || s.attemptDone) {
            // A callback for an attempt already timed out or replaced
            // by a retry — never let it vote on the new attempt.
            AppLog.d("late sent result for " + id + " attempt " + attempt
                    + " — ignored");
            return;
        }
        if (part < 0 || part >= s.expectedParts) return;
        if (s.partResults == null) s.partResults = new HashMap<>();
        s.partResults.put(part, resultCode);
        if (s.partResults.size() < s.expectedParts) return;
        int firstErr = Activity.RESULT_OK;
        for (int code : s.partResults.values()) {
            if (code != Activity.RESULT_OK) {
                firstErr = code;
                break;
            }
        }
        if (firstErr == Activity.RESULT_OK) {
            s.attemptDone = true;
            cancelWatchdog(s);
            inFlight.remove(s.id);
            AppLog.i("sms_out " + s.id + " sent to " + s.to
                    + " on attempt " + s.attempt);
            emit(MessageProto.STATE_SENT, s, null, null, null);
        } else {
            attemptFailed(s, SmsError.name(firstErr), firstErr);
        }
    }

    private void armWatchdog(Send s, final int attempt) {
        cancelWatchdog(s);
        s.watchdog = scheduler.schedule(() -> {
            if (s.attemptDone || s.attempt != attempt) return;
            AppLog.e("sms_out " + s.id + " attempt " + attempt
                    + " timed out waiting for sent results");
            attemptFailed(s, SmsError.TIMEOUT, null);
        }, WATCHDOG_MS, TimeUnit.MILLISECONDS);
    }

    private void cancelWatchdog(Send s) {
        if (s.watchdog != null) {
            s.watchdog.cancel(false);
            s.watchdog = null;
        }
    }

    /** The current attempt is over: emit `retrying` or final `failed`. */
    private void attemptFailed(Send s, String error, Integer errorCode) {
        if (s.attemptDone) return;
        s.attemptDone = true;
        cancelWatchdog(s);
        if (s.attempt < s.maxAttempts) {
            AppLog.i("sms_out " + s.id + " attempt " + s.attempt
                    + " failed (" + error + ") — retrying in "
                    + s.intervalS + "s");
            emit(MessageProto.STATE_RETRYING, s, s.intervalS,
                    error, errorCode);
            scheduler.schedule(() -> startAttempt(s),
                    s.intervalS, TimeUnit.SECONDS);
        } else {
            inFlight.remove(s.id);
            AppLog.e("sms_out " + s.id + " failed after " + s.attempt
                    + " attempts (" + error + ")");
            emit(MessageProto.STATE_FAILED, s, null, error, errorCode);
        }
    }

    private void emit(String state, Send s, Integer retryInS,
                      String error, Integer errorCode) {
        try {
            JSONObject m = MessageProto.deliveryStatus(
                    s.reportId, s.to, MessageProto.STATE_SENT.equals(state),
                    state, s.attempt, s.maxAttempts, retryInS,
                    error, errorCode);
            GatewayService.enqueue(m);
        } catch (JSONException e) {
            AppLog.e("failed to build " + state + " status: " + e);
        }
    }

    /**
     * The `SmsManager` for the requested SIM —
     * getSmsManagerForSubscriptionId is API 22+, so a sim tag on an
     * older device or a stale/invalid sub id falls back to the default.
     */
    private SmsManager smsManager(int sim) {
        SmsManager sm = null;
        if (sim >= 0 && Build.VERSION.SDK_INT >= 22) {
            try {
                sm = SmsManager.getSmsManagerForSubscriptionId(sim);
            } catch (Exception e) {
                AppLog.e("sim " + sim + " unresolved: " + e);
            }
        }
        if (sm == null) sm = SmsManager.getDefault();
        return sm;
    }
}
