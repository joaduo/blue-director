package com.bluesms.android;

import android.content.ContentResolver;
import android.content.ContentValues;
import android.database.Cursor;
import android.net.Uri;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Reads/writes the shared SMS provider (content://sms). Pre-KitKat every
 * app with the SMS permissions shares the telephony provider, so threads
 * here are the same ones the stock texting app shows.
 */
public final class SmsStore {

    public static final Uri SMS_URI = Uri.parse("content://sms");

    public static final int TYPE_INBOX = 1;
    public static final int TYPE_SENT = 2;

    public static final class ThreadRow {
        public long threadId;
        public String address;
        public String snippet;
        public long date;
    }

    public static final class Message {
        public long id;
        public long threadId;
        public String address;
        public String body;
        public long date;
        public int type;
        public boolean isMine() {
            return type == TYPE_SENT;
        }
    }

    private SmsStore() {}

    /** Threads newest-first, grouped by thread_id from the flat sms table. */
    public static List<ThreadRow> listThreads(ContentResolver cr) {
        Map<Long, ThreadRow> byThread = new LinkedHashMap<>();
        Cursor c = cr.query(SMS_URI,
                new String[]{"thread_id", "address", "body", "date"},
                null, null, "date DESC");
        if (c == null) return new ArrayList<>(byThread.values());
        try {
            while (c.moveToNext()) {
                long threadId = c.getLong(0);
                if (byThread.containsKey(threadId)) continue;
                ThreadRow row = new ThreadRow();
                row.threadId = threadId;
                row.address = c.getString(1);
                row.snippet = c.getString(2);
                row.date = c.getLong(3);
                byThread.put(threadId, row);
            }
        } finally {
            c.close();
        }
        return new ArrayList<>(byThread.values());
    }

    public static List<Message> listMessages(ContentResolver cr, long threadId) {
        List<Message> out = new ArrayList<>();
        Cursor c = cr.query(SMS_URI,
                new String[]{"_id", "thread_id", "address", "body", "date", "type"},
                "thread_id = ?", new String[]{String.valueOf(threadId)},
                "date ASC");
        if (c == null) return out;
        try {
            while (c.moveToNext()) {
                Message m = new Message();
                m.id = c.getLong(0);
                m.threadId = c.getLong(1);
                m.address = c.getString(2);
                m.body = c.getString(3);
                m.date = c.getLong(4);
                m.type = c.getInt(5);
                out.add(m);
            }
        } finally {
            c.close();
        }
        return out;
    }

    /** Records a message we sent so it shows up in the shared provider. */
    public static void insertSent(ContentResolver cr, String address, String body) {
        ContentValues v = new ContentValues();
        v.put("address", address);
        v.put("body", body);
        v.put("date", System.currentTimeMillis());
        v.put("type", TYPE_SENT);
        v.put("read", 1);
        cr.insert(SMS_URI, v);
    }

    /** Marks every message in a thread read. */
    public static void markThreadRead(ContentResolver cr, long threadId) {
        ContentValues v = new ContentValues();
        v.put("read", 1);
        cr.update(SMS_URI, v, "thread_id = ?",
                new String[]{String.valueOf(threadId)});
    }
}
