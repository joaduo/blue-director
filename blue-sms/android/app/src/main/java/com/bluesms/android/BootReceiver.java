package com.bluesms.android;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** Restarts the client link after a phone reboot. */
public class BootReceiver extends BroadcastReceiver {

    @Override
    public void onReceive(Context ctx, Intent intent) {
        if (Intent.ACTION_BOOT_COMPLETED.equals(intent.getAction())) {
            GatewayService.ensureRunning(ctx);
        }
    }
}
