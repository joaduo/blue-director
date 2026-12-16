package com.bluesms.android;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

import org.json.JSONObject;
import org.junit.Test;

import java.util.List;

public class MessageProtoTest {

    @Test
    public void smsInShape() throws Exception {
        JSONObject m = MessageProto.smsIn("+54911", "aGVsbG8=", 42L, 2);
        assertEquals("sms_in", m.getString("type"));
        assertEquals("+54911", m.getString("from"));
        assertEquals("aGVsbG8=", m.getString("payload_b64"));
        assertEquals(42L, m.getLong("ts"));
        assertEquals(2, m.getInt("sim"));
    }

    @Test
    public void smsInUnknownSimOmitted() throws Exception {
        JSONObject m = MessageProto.smsIn("+54911", "aGVsbG8=", 42L, -1);
        assertTrue(!m.has("sim"));
    }

    @Test
    public void ackShape() throws Exception {
        JSONObject m = MessageProto.ack("+54911", true);
        assertEquals("ack", m.getString("type"));
        assertEquals("+54911", m.getString("to"));
        assertTrue(m.getBoolean("ok"));
    }

    @Test
    public void statusRetryingShape() throws Exception {
        JSONObject m = MessageProto.deliveryStatus(
                "out9f3c1a", "+54911", false, MessageProto.STATE_RETRYING,
                1, 4, 30, "radio_off", 4);
        assertEquals("ack", m.getString("type"));
        assertEquals("out9f3c1a", m.getString("id"));
        assertEquals("+54911", m.getString("to"));
        assertTrue(!m.getBoolean("ok"));
        assertEquals("retrying", m.getString("state"));
        assertEquals(1, m.getInt("attempt"));
        assertEquals(4, m.getInt("max_attempts"));
        assertEquals(30, m.getInt("retry_in_s"));
        assertEquals("radio_off", m.getString("error"));
        assertEquals(4, m.getInt("error_code"));
    }

    @Test
    public void statusSentShape() throws Exception {
        JSONObject m = MessageProto.deliveryStatus(
                "out9f3c1a", "+54911", true, MessageProto.STATE_SENT,
                2, 4, null, null, null);
        assertTrue(m.getBoolean("ok"));
        assertEquals("sent", m.getString("state"));
        assertTrue(!m.has("retry_in_s"));
        assertTrue(!m.has("error"));
        assertTrue(!m.has("error_code"));
    }

    @Test
    public void statusFailedShape() throws Exception {
        JSONObject m = MessageProto.deliveryStatus(
                "out9f3c1a", "+54911", false, MessageProto.STATE_FAILED,
                4, 4, null, "generic_failure", 1);
        assertEquals("failed", m.getString("state"));
        assertEquals("generic_failure", m.getString("error"));
        assertEquals(1, m.getInt("error_code"));
        assertTrue(!m.has("retry_in_s"));
    }

    @Test
    public void statusTimeoutHasNoErrorCode() throws Exception {
        JSONObject m = MessageProto.deliveryStatus(
                "out9f3c1a", "+54911", false, MessageProto.STATE_FAILED,
                4, 4, null, SmsError.TIMEOUT, null);
        assertEquals("timeout", m.getString("error"));
        assertTrue(!m.has("error_code"));
    }

    @Test
    public void statusWithoutIdOmitsTheField() throws Exception {
        // Legacy peers never sent an id — nothing is echoed back.
        for (String id : new String[]{null, ""}) {
            JSONObject m = MessageProto.deliveryStatus(
                    id, "+54911", true, MessageProto.STATE_SENT,
                    1, 1, null, null, null);
            assertTrue(!m.has("id"));
        }
    }

    @Test
    public void pingShape() throws Exception {
        assertEquals("ping", MessageProto.ping().getString("type"));
    }

    @Test
    public void helloShape() throws Exception {
        JSONObject m = MessageProto.hello("0.1.0-dev");
        assertEquals("hello", m.getString("type"));
        assertEquals("blue-sms-android", m.getString("app"));
        assertEquals("0.1.0-dev", m.getString("version"));
    }

    @Test
    public void configAllowlist() throws Exception {
        JSONObject m = new JSONObject(
                "{\"type\":\"config\",\"allowlist\":[\"+54911*\",\"*\"]}");
        List<String> list = MessageProto.configAllowlist(m);
        assertEquals(2, list.size());
        assertEquals("+54911*", list.get(0));
    }

    @Test
    public void configWithoutAllowlist() throws Exception {
        JSONObject m = new JSONObject("{\"type\":\"config\"}");
        assertNull(MessageProto.configAllowlist(m));
    }

    @Test
    public void smsOutParse() throws Exception {
        JSONObject m = new JSONObject(
                "{\"type\":\"sms_out\",\"to\":\"+54911\",\"payload_b64\":\"aGk=\"}");
        assertEquals("sms_out", MessageProto.type(m));
        assertEquals("+54911", m.getString("to"));
        assertEquals("aGk=", m.getString("payload_b64"));
    }
}
