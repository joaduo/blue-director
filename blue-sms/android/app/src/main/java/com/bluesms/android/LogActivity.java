package com.bluesms.android;

import android.os.Bundle;
import android.view.View;
import android.view.ViewGroup;
import android.widget.AdapterView;
import android.widget.ArrayAdapter;
import android.widget.BaseAdapter;
import android.widget.Button;
import android.widget.ListView;
import android.widget.Spinner;
import android.widget.TextView;

import java.util.ArrayList;
import java.util.List;

/**
 * In-app log console with a level dropdown. At `debug` every inbound SMS
 * is logged with full detail — this is how we observe real sender-number
 * formats on the target handset/carrier.
 */
public class LogActivity extends LinkStatusActivity {

    private final List<AppLog.Entry> entries = new ArrayList<>();
    private LogAdapter adapter;
    private ListView list;

    private final AppLog.Listener listener = e -> runOnUiThread(() -> {
        entries.add(e);
        adapter.notifyDataSetChanged();
        if (!entries.isEmpty()) {
            list.setSelection(entries.size() - 1);
        }
    });

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        AppLog.init(this);
        setContentView(R.layout.activity_log);
        setTitle("Log");

        Spinner level = findViewById(R.id.log_level);
        Button clear = findViewById(R.id.log_clear);
        list = findViewById(R.id.log_list);

        ArrayAdapter<String> levelAdapter = new ArrayAdapter<>(this,
                android.R.layout.simple_spinner_item,
                AppLog.LEVEL_NAMES);
        levelAdapter.setDropDownViewResource(
                android.R.layout.simple_spinner_dropdown_item);
        level.setAdapter(levelAdapter);
        level.setSelection(AppLog.getLevel());
        level.setOnItemSelectedListener(new AdapterView.OnItemSelectedListener() {
            @Override
            public void onItemSelected(AdapterView<?> p, View v, int pos, long id) {
                AppLog.setLevel(LogActivity.this, pos);
            }
            @Override public void onNothingSelected(AdapterView<?> p) {}
        });

        clear.setOnClickListener(v -> {
            AppLog.clear();
            entries.clear();
            adapter.notifyDataSetChanged();
        });

        adapter = new LogAdapter();
        list.setAdapter(adapter);
        list.setTranscriptMode(ListView.TRANSCRIPT_MODE_ALWAYS_SCROLL);
    }

    @Override
    protected void onResume() {
        super.onResume();
        entries.clear();
        entries.addAll(AppLog.entries());
        adapter.notifyDataSetChanged();
        AppLog.addListener(listener);
    }

    @Override
    protected void onPause() {
        AppLog.removeListener(listener);
        super.onPause();
    }

    private class LogAdapter extends BaseAdapter {
        @Override public int getCount() { return entries.size(); }
        @Override public Object getItem(int i) { return entries.get(i); }
        @Override public long getItemId(int i) { return i; }

        @Override
        public View getView(int i, View v, ViewGroup parent) {
            if (v == null) {
                v = getLayoutInflater().inflate(R.layout.row_log, parent, false);
            }
            AppLog.Entry e = entries.get(i);
            TextView tv = (TextView) v;
            tv.setText(e.toString());
            tv.setTextColor(colorFor(e.level));
            return v;
        }

        private int colorFor(int level) {
            switch (level) {
                case AppLog.DEBUG: return 0xFF9E9E9E;
                case AppLog.INFO: return 0xFFDDDDDD;
                case AppLog.ERROR: return 0xFFFF8A65;
                default: return 0xFFE53935;
            }
        }
    }
}
