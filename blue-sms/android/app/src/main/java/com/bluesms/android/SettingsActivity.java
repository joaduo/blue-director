package com.bluesms.android;

import android.os.Bundle;
import android.widget.Button;
import android.widget.EditText;
import android.widget.Toast;

import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.Socket;

/**
 * The only local settings: Blue SMS Client host/port plus the outbound
 * retry policy (retries after the first attempt, delay between them).
 * The sender allowlist is pushed by the client — the app holds no
 * local security config.
 */
public class SettingsActivity extends LinkStatusActivity {

    private static final int PROBE_TIMEOUT_MS = 5_000;

    private EditText host;
    private EditText port;
    private EditText retryCount;
    private EditText retryInterval;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        setContentView(R.layout.activity_settings);
        setTitle("Settings");

        host = findViewById(R.id.settings_host);
        port = findViewById(R.id.settings_port);
        retryCount = findViewById(R.id.settings_retry_count);
        retryInterval = findViewById(R.id.settings_retry_interval);
        Button save = findViewById(R.id.settings_save);
        Button test = findViewById(R.id.settings_test);

        host.setText(GatewayService.host(this));
        port.setText(String.valueOf(GatewayService.port(this)));
        retryCount.setText(String.valueOf(GatewayService.retryCount(this)));
        retryInterval.setText(
                String.valueOf(GatewayService.retryIntervalS(this)));

        save.setOnClickListener(v -> save());
        test.setOnClickListener(v -> testServer());
    }

    /** The port field, validated — or null with a Toast already shown. */
    private Integer portValue() {
        int p;
        try {
            p = Integer.parseInt(port.getText().toString().trim());
        } catch (NumberFormatException e) {
            Toast.makeText(this, "Port must be a number", Toast.LENGTH_SHORT).show();
            return null;
        }
        if (p <= 0 || p > 65535) {
            Toast.makeText(this, "Port out of range", Toast.LENGTH_SHORT).show();
            return null;
        }
        return p;
    }

    /**
     * Both retry fields, validated — or null with a Toast already
     * shown. Bounds match {@link GatewayService#retryCount}/
     * {@link GatewayService#retryIntervalS}'s clamps.
     */
    private int[] retryValues() {
        int count, interval;
        try {
            count = Integer.parseInt(
                    retryCount.getText().toString().trim());
            interval = Integer.parseInt(
                    retryInterval.getText().toString().trim());
        } catch (NumberFormatException e) {
            Toast.makeText(this, "Retries and interval must be numbers",
                    Toast.LENGTH_SHORT).show();
            return null;
        }
        if (count < 0 || count > GatewayService.MAX_RETRY_COUNT) {
            Toast.makeText(this, "Retries must be 0–"
                    + GatewayService.MAX_RETRY_COUNT,
                    Toast.LENGTH_SHORT).show();
            return null;
        }
        if (interval < 1 || interval > GatewayService.MAX_RETRY_INTERVAL_S) {
            Toast.makeText(this, "Retry interval must be 1–"
                    + GatewayService.MAX_RETRY_INTERVAL_S + " s",
                    Toast.LENGTH_SHORT).show();
            return null;
        }
        return new int[]{count, interval};
    }

    private void save() {
        Integer p = portValue();
        if (p == null) return;
        int[] retry = retryValues();
        if (retry == null) return;
        String h = host.getText().toString().trim();
        GatewayService.saveAddress(this, h, p);
        GatewayService.saveRetrySettings(this, retry[0], retry[1]);
        GatewayService.ensureRunning(this);
        AppLog.i("client address saved: " + h + ":" + p
                + " (retries=" + retry[0] + " interval=" + retry[1] + "s)");
        finish();
    }

    /**
     * Raw TCP reachability probe of the address in the fields — through
     * adb reverse it proves the whole USB path, not just the service
     * state. Also saves the address and kicks the connect loop (the
     * SETTINGS_CHANGED receiver closes the socket, so it retries
     * immediately). The socket is touched on a background thread only.
     */
    private void testServer() {
        Integer p = portValue();
        if (p == null) return;
        int[] retry = retryValues();
        if (retry == null) return;
        String h = host.getText().toString().trim();
        GatewayService.saveAddress(this, h, p);
        GatewayService.saveRetrySettings(this, retry[0], retry[1]);
        GatewayService.ensureRunning(this);
        new Thread(() -> {
            String msg;
            Socket s = new Socket();
            try {
                s.connect(new InetSocketAddress(h, p), PROBE_TIMEOUT_MS);
                msg = h + ":" + p + " reachable";
            } catch (IOException e) {
                msg = h + ":" + p + " unreachable: " + e.getMessage();
            } finally {
                try {
                    s.close();
                } catch (IOException ignore) {
                }
            }
            msg += " (link " + GatewayService.statusName(
                    GatewayService.getStatus()) + ")";
            String toast = msg;
            runOnUiThread(() -> Toast.makeText(
                    this, toast, Toast.LENGTH_LONG).show());
        }, "settings-probe").start();
    }
}
