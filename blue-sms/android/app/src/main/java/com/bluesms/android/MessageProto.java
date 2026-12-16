package com.bluesms.android;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

/**
 * Wire messages between Blue SMS Android and Blue SMS Client —
 * newline-delimited JSON over a raw TCP socket. Builders/parsers only;
 * framing lives in {@link GatewayService}.
 *
 * App -> client: hello, sms_in {from, payload_b64, ts}, ack (delivery
 * status — legacy {to, ok} or the id-correlated {id, to, ok, state,
 * attempt, max_attempts, retry_in_s?, error?, error_code?} lifecycle),
 * ping.
 * Gateway -> app: config {allowlist}, sms_out {id?, to, payload_b64,
 * sim?}, pong.
 */
public final class MessageProto {

    public static final String HELLO = "hello";
    public static final String SMS_IN = "sms_in";
    public static final String ACK = "ack";
    public static final String PING = "ping";
    public static final String CONFIG = "config";
    public static final String SMS_OUT = "sms_out";
    public static final String PONG = "pong";

    // `ack.state` — one per failed attempt with retries left, then
    // exactly one terminal state per outbound id.
    public static final String STATE_RETRYING = "retrying";
    public static final String STATE_SENT = "sent";
    public static final String STATE_FAILED = "failed";

    private MessageProto() {}

    public static JSONObject hello(String version) throws JSONException {
        return new JSONObject()
                .put("type", HELLO)
                .put("app", "blue-sms-android")
                .put("version", version);
    }

    /** Non-throwing variant — a hello that can't serialize is still sent. */
    public static JSONObject safeHello(String version) {
        try {
            return hello(version);
        } catch (JSONException e) {
            return new JSONObject();
        }
    }

    /**
     * `sim` is the receiving SIM's subscription/slot id, or -1 when the
     * device/ROM doesn't report one (single-SIM, pre-API-22). Omitted
     * from the wire when negative — the client echoes it back in
     * `sms_out` so the reply leaves by the same SIM.
     */
    public static JSONObject smsIn(String from, byte[] payload, long tsMs,
                                   int sim)
            throws JSONException {
        JSONObject m = new JSONObject()
                .put("type", SMS_IN)
                .put("from", from)
                .put("payload_b64", android.util.Base64.encodeToString(
                        payload, android.util.Base64.NO_WRAP))
                .put("ts", tsMs);
        if (sim >= 0) m.put("sim", sim);
        return m;
    }

    /** Same as {@link #smsIn} but takes pre-encoded base64 — for tests. */
    public static JSONObject smsIn(String from, String payloadB64, long tsMs,
                                   int sim)
            throws JSONException {
        JSONObject m = new JSONObject()
                .put("type", SMS_IN)
                .put("from", from)
                .put("payload_b64", payloadB64)
                .put("ts", tsMs);
        if (sim >= 0) m.put("sim", sim);
        return m;
    }

    public static JSONObject ack(String to, boolean ok) throws JSONException {
        return new JSONObject().put("type", ACK).put("to", to).put("ok", ok);
    }

    /**
     * Delivery status of one outbound send — one frame per attempt
     * outcome, correlated by the client's `sms_out` `id`. `to`/`ok`
     * stay for legacy peers; `attempt` is 1-based, `max_attempts` the
     * configured total (1 + retries). `retry_in_s` rides only
     * `retrying`; `error` is a stable machine string (see
     * {@link SmsError}) and `error_code` the raw radio result code
     * when there is one. A null/empty `id` is omitted — a legacy
     * client never sent one.
     */
    public static JSONObject deliveryStatus(String id, String to, boolean ok,
                                            String state, int attempt,
                                            int maxAttempts,
                                            Integer retryInS, String error,
                                            Integer errorCode)
            throws JSONException {
        JSONObject m = new JSONObject()
                .put("type", ACK)
                .put("to", to)
                .put("ok", ok)
                .put("state", state)
                .put("attempt", attempt)
                .put("max_attempts", maxAttempts);
        if (id != null && !id.isEmpty()) m.put("id", id);
        if (retryInS != null) m.put("retry_in_s", retryInS.intValue());
        if (error != null) m.put("error", error);
        if (errorCode != null) m.put("error_code", errorCode.intValue());
        return m;
    }

    public static JSONObject ping() {
        try {
            return new JSONObject().put("type", PING);
        } catch (JSONException e) {
            return new JSONObject();
        }
    }

    public static String type(JSONObject msg) {
        return msg.optString("type", "");
    }

    /** Extracts the allowlist from a `config` message; null if absent. */
    public static java.util.List<String> configAllowlist(JSONObject msg) {
        JSONArray arr = msg.optJSONArray("allowlist");
        return arr == null ? null : Glob.parseJson(arr);
    }
}
