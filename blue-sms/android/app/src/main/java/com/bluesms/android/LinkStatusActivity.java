package com.bluesms.android;

import android.app.Activity;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;

/**
 * Shared base for every screen: badges the action-bar app icon with the
 * gateway link state (green connected / amber reconnecting / red down)
 * and re-renders on every {@link GatewayService#ACTION_LINK_STATUS}
 * broadcast while resumed. Settings-changed rides the
 * same receiver so an edited/emptied host repaints immediately.
 */
public abstract class LinkStatusActivity extends Activity {

    private final BroadcastReceiver linkReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context ctx, Intent i) {
            renderLinkStatus();
        }
    };

    @Override
    protected void onResume() {
        super.onResume();
        IntentFilter f = new IntentFilter(GatewayService.ACTION_LINK_STATUS);
        f.addAction(GatewayService.ACTION_SETTINGS_CHANGED);
        registerReceiver(linkReceiver, f);
        renderLinkStatus();
    }

    @Override
    protected void onPause() {
        unregisterReceiver(linkReceiver);
        super.onPause();
    }

    /**
     * Subclass hook for its own link-state UI (the main screen's status
     * strip). Runs on the UI thread after the badge repaints.
     */
    protected void onLinkStatusChanged() {}

    private void renderLinkStatus() {
        LinkStatusIcon.apply(this, GatewayService.getStatus());
        onLinkStatusChanged();
    }
}
