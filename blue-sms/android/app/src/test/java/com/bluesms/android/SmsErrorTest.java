package com.bluesms.android;

import static org.junit.Assert.assertEquals;

import org.junit.Test;

public class SmsErrorTest {

    @Test
    public void knownResultCodes() {
        // Raw ints: the SmsManager constants inline to these values.
        assertEquals("generic_failure", SmsError.name(1));
        assertEquals("radio_off", SmsError.name(2));
        assertEquals("null_pdu", SmsError.name(3));
        assertEquals("no_service", SmsError.name(4));
    }

    @Test
    public void unknownCodesMapToUnknown() {
        assertEquals("unknown", SmsError.name(0));
        assertEquals("unknown", SmsError.name(5));
        assertEquals("unknown", SmsError.name(-1));
        assertEquals("unknown", SmsError.name(999));
    }

    @Test
    public void nonRadioErrors() {
        assertEquals("timeout", SmsError.TIMEOUT);
        assertEquals("exception", SmsError.EXCEPTION);
        assertEquals("unknown", SmsError.UNKNOWN);
    }
}
