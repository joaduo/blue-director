package com.bluesms.android;

import android.telephony.SmsManager;

/**
 * Radio result codes → the wire's stable lowercase `error` strings.
 * Pure mapping, no Android runtime — unit-testable.
 */
public final class SmsError {

    // Non-radio failures the wire also knows about.
    public static final String TIMEOUT = "timeout";
    public static final String EXCEPTION = "exception";
    public static final String UNKNOWN = "unknown";

    private SmsError() {}

    /** The `error` string for an `SmsManager.RESULT_ERROR_*` code. */
    public static String name(int resultCode) {
        switch (resultCode) {
            // These constants inline to literal ints — they stay
            // correct even on API levels where a given constant did
            // not exist yet in the framework.
            case SmsManager.RESULT_ERROR_NO_SERVICE:
                return "no_service";
            case SmsManager.RESULT_ERROR_RADIO_OFF:
                return "radio_off";
            case SmsManager.RESULT_ERROR_NULL_PDU:
                return "null_pdu";
            case SmsManager.RESULT_ERROR_GENERIC_FAILURE:
                return "generic_failure";
            default:
                return UNKNOWN;
        }
    }
}
