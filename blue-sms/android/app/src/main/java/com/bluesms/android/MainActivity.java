package com.bluesms.android;

import android.Manifest;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Bundle;
import android.view.Menu;
import android.view.MenuItem;
import android.view.View;
import android.view.ViewGroup;
import android.widget.AdapterView;
import android.widget.BaseAdapter;
import android.widget.ListView;
import android.widget.TextView;

import java.text.DateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;

/**
 * Thread list — the phone's SMS app home. Reads the shared SMS provider,
 * so threads are the same ones the stock texting app shows. The header
 * shows the Blue SMS Client link state.
 */
public class MainActivity extends LinkStatusActivity {

    private static final String[] SMS_PERMS = {
            Manifest.permission.RECEIVE_SMS,
            Manifest.permission.READ_SMS,
            Manifest.permission.SEND_SMS,
    };

    private final List<SmsStore.ThreadRow> threads = new ArrayList<>();
    private ThreadAdapter adapter;
    private TextView statusText;
    private ListView list;

    private final BroadcastReceiver smsReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context ctx, Intent i) {
            reload();
        }
    };

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        AppLog.init(this);
        setContentView(R.layout.activity_main);

        statusText = findViewById(R.id.link_status);
        list = findViewById(R.id.thread_list);
        adapter = new ThreadAdapter();
        list.setAdapter(adapter);
        list.setOnItemClickListener(new AdapterView.OnItemClickListener() {
            @Override
            public void onItemClick(AdapterView<?> p, View v, int pos, long id) {
                SmsStore.ThreadRow row = threads.get(pos);
                startActivity(new Intent(MainActivity.this, ThreadActivity.class)
                        .putExtra(ThreadActivity.EXTRA_THREAD_ID, row.threadId)
                        .putExtra(ThreadActivity.EXTRA_ADDRESS, row.address));
            }
        });

        requestSmsPermissionsIfNeeded();
        GatewayService.ensureRunning(this);
    }

    @Override
    protected void onResume() {
        super.onResume();
        registerReceiver(smsReceiver,
                new IntentFilter(GatewayService.ACTION_SMS_CHANGED));
        reload();
    }

    @Override
    protected void onPause() {
        unregisterReceiver(smsReceiver);
        super.onPause();
    }

    @Override
    protected void onLinkStatusChanged() {
        int s = GatewayService.getStatus();
        String label = "Blue SMS Client: " + GatewayService.statusName(s);
        String host = GatewayService.host(this);
        if (host.isEmpty()) {
            label = "Blue SMS Client: not configured";
        } else if (s == GatewayService.CONNECTED) {
            label += " (" + host + ")";
        }
        statusText.setText(label);
    }

    private void requestSmsPermissionsIfNeeded() {
        if (Build.VERSION.SDK_INT < 23) return;
        List<String> missing = new ArrayList<>();
        for (String p : SMS_PERMS) {
            if (checkSelfPermission(p) != PackageManager.PERMISSION_GRANTED) {
                missing.add(p);
            }
        }
        if (!missing.isEmpty()) {
            requestPermissions(missing.toArray(new String[0]), 1);
        }
    }

    @Override
    public void onRequestPermissionsResult(int req, String[] perms, int[] grants) {
        reload();
    }

    private void reload() {
        new Thread(() -> {
            final List<SmsStore.ThreadRow> rows;
            try {
                rows = SmsStore.listThreads(getContentResolver());
            } catch (SecurityException e) {
                return;
            }
            runOnUiThread(() -> {
                threads.clear();
                threads.addAll(rows);
                adapter.notifyDataSetChanged();
            });
        }).start();
    }

    @Override
    public boolean onCreateOptionsMenu(Menu menu) {
        menu.add(0, 1, 0, "Log").setIcon(android.R.drawable.ic_menu_info_details)
                .setShowAsAction(MenuItem.SHOW_AS_ACTION_ALWAYS);
        menu.add(0, 2, 0, "Settings").setIcon(android.R.drawable.ic_menu_preferences)
                .setShowAsAction(MenuItem.SHOW_AS_ACTION_ALWAYS);
        return true;
    }

    @Override
    public boolean onOptionsItemSelected(MenuItem item) {
        switch (item.getItemId()) {
            case 1:
                startActivity(new Intent(this, LogActivity.class));
                return true;
            case 2:
                startActivity(new Intent(this, SettingsActivity.class));
                return true;
            default:
                return super.onOptionsItemSelected(item);
        }
    }

    private class ThreadAdapter extends BaseAdapter {
        private final DateFormat fmt =
                DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT);

        @Override public int getCount() { return threads.size(); }
        @Override public Object getItem(int i) { return threads.get(i); }
        @Override public long getItemId(int i) { return threads.get(i).threadId; }

        @Override
        public View getView(int i, View v, ViewGroup parent) {
            if (v == null) {
                v = getLayoutInflater().inflate(R.layout.row_thread, parent, false);
            }
            SmsStore.ThreadRow row = threads.get(i);
            ((TextView) v.findViewById(R.id.row_title)).setText(
                    row.address == null ? "Unknown" : row.address);
            ((TextView) v.findViewById(R.id.row_snippet)).setText(
                    row.snippet == null ? "" : row.snippet);
            ((TextView) v.findViewById(R.id.row_date)).setText(
                    fmt.format(new Date(row.date)));
            return v;
        }
    }
}
