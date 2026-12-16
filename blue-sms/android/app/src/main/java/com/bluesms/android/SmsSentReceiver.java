package com.bluesms.android;

import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/**
 * Per-part sent results of gateway `sms_out` sends — the
 * {@link PendingIntent}s {@link SmsSendManager} attaches to
 * `sendTextMessage`/`sendMultipartTextMessage` land here on the
 * app-private `<applicationId>.SMS_SENT` action. Manifest receivers
 * are instantiated per broadcast, so the result is handed to the
 * manager's static instance; a dead service drops it.
 */
public class SmsSentReceiver extends BroadcastReceiver {

    @Override
    public void onReceive(Context ctx, Intent intent) {
        AppLog.init(ctx);
        SmsSendManager mgr = SmsSendManager.get();
        if (mgr == null) return;
        String id = intent.getStringExtra(SmsSendManager.EXTRA_ID);
        int attempt = intent.getIntExtra(SmsSendManager.EXTRA_ATTEMPT, 0);
        int part = intent.getIntExtra(SmsSendManager.EXTRA_PART, 0);
        mgr.onPartResult(id, attempt, part, getResultCode());
    }
}
