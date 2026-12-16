package com.bluesms.android;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.os.Bundle;
import android.telephony.SmsManager;
import android.view.View;
import android.view.ViewGroup;
import android.widget.BaseAdapter;
import android.widget.Button;
import android.widget.EditText;
import android.widget.ListView;
import android.widget.TextView;
import android.widget.Toast;

import java.text.DateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.List;

/** Per-thread message view with a composer — a normal texting surface. */
public class ThreadActivity extends LinkStatusActivity {

    public static final String EXTRA_THREAD_ID = "thread_id";
    public static final String EXTRA_ADDRESS = "address";

    private long threadId;
    private String address;
    private final List<SmsStore.Message> messages = new ArrayList<>();
    private MessageAdapter adapter;
    private ListView list;
    private EditText input;

    private final BroadcastReceiver smsReceiver = new BroadcastReceiver() {
        @Override public void onReceive(Context ctx, Intent i) {
            reload();
        }
    };

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        setContentView(R.layout.activity_thread);

        threadId = getIntent().getLongExtra(EXTRA_THREAD_ID, -1);
        address = getIntent().getStringExtra(EXTRA_ADDRESS);
        setTitle(address == null ? "Conversation" : address);

        list = findViewById(R.id.message_list);
        input = findViewById(R.id.composer_input);
        Button send = findViewById(R.id.composer_send);

        adapter = new MessageAdapter();
        list.setAdapter(adapter);
        list.setTranscriptMode(ListView.TRANSCRIPT_MODE_ALWAYS_SCROLL);

        send.setOnClickListener(v -> sendCurrentText());
    }

    @Override
    protected void onResume() {
        super.onResume();
        registerReceiver(smsReceiver,
                new IntentFilter(GatewayService.ACTION_SMS_CHANGED));
        reload();
        try {
            SmsStore.markThreadRead(getContentResolver(), threadId);
        } catch (SecurityException ignore) {
        }
    }

    @Override
    protected void onPause() {
        unregisterReceiver(smsReceiver);
        super.onPause();
    }

    private void sendCurrentText() {
        String text = input.getText().toString();
        if (text.isEmpty() || address == null) return;
        try {
            SmsManager sm = SmsManager.getDefault();
            ArrayList<String> parts = sm.divideMessage(text);
            if (parts.size() > 1) {
                sm.sendMultipartTextMessage(address, null, parts, null, null);
            } else {
                sm.sendTextMessage(address, null, text, null, null);
            }
            SmsStore.insertSent(getContentResolver(), address, text);
            input.setText("");
            reload();
        } catch (Exception e) {
            AppLog.e("send to " + address + " failed: " + e.getMessage());
            Toast.makeText(this, "Send failed", Toast.LENGTH_SHORT).show();
        }
    }

    private void reload() {
        new Thread(() -> {
            final List<SmsStore.Message> rows;
            try {
                rows = SmsStore.listMessages(getContentResolver(), threadId);
            } catch (SecurityException e) {
                return;
            }
            runOnUiThread(() -> {
                messages.clear();
                messages.addAll(rows);
                adapter.notifyDataSetChanged();
                if (!messages.isEmpty()) {
                    list.setSelection(messages.size() - 1);
                }
            });
        }).start();
    }

    private class MessageAdapter extends BaseAdapter {
        private final DateFormat fmt =
                DateFormat.getDateTimeInstance(DateFormat.SHORT, DateFormat.SHORT);

        @Override public int getCount() { return messages.size(); }
        @Override public Object getItem(int i) { return messages.get(i); }
        @Override public long getItemId(int i) { return messages.get(i).id; }

        @Override
        public int getViewTypeCount() { return 2; }

        @Override
        public int getItemViewType(int i) {
            return messages.get(i).isMine() ? 1 : 0;
        }

        @Override
        public View getView(int i, View v, ViewGroup parent) {
            SmsStore.Message m = messages.get(i);
            if (v == null) {
                v = getLayoutInflater().inflate(
                        m.isMine() ? R.layout.row_msg_out : R.layout.row_msg_in,
                        parent, false);
            }
            String stamp = fmt.format(new Date(m.date));
            String who = m.isMine() ? "me" : (m.address == null ? "?" : m.address);
            ((TextView) v.findViewById(R.id.msg_meta)).setText(who + " · " + stamp);
            ((TextView) v.findViewById(R.id.msg_body)).setText(m.body);
            return v;
        }
    }
}
