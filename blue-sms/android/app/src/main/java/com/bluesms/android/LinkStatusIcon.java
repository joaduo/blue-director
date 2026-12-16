package com.bluesms.android;

import android.app.ActionBar;
import android.app.Activity;
import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.RectF;
import android.graphics.drawable.BitmapDrawable;
import android.graphics.drawable.Drawable;

import java.util.HashMap;
import java.util.Map;

/**
 * The app icon with a link-state badge: the same blue rounded tile as
 * {@code ic_launcher} plus a bottom-right dot — green connected, amber
 * reconnecting, red down or not configured. Bitmaps are drawn once per
 * (state, pixel size) and cached, so broadcast traffic never allocates.
 */
final class LinkStatusIcon {

    static final int GREEN = 0xFF43A047;
    static final int AMBER = 0xFFFDD835;
    static final int RED = 0xFFE53935;
    private static final int TILE = 0xFF1565C0;
    private static final int BADGE_RING = 0xFF102027;

    private static final int ICON_DP = 48;
    private static final Map<Integer, Drawable> cache = new HashMap<>();

    private LinkStatusIcon() {}

    /** Pure state → badge color mapping (unit-tested on the JVM). */
    static int badgeColor(int state) {
        switch (state) {
            case GatewayService.CONNECTED: return GREEN;
            case GatewayService.CONNECTING: return AMBER;
            default: return RED;
        }
    }

    /** Sets the badged icon on the activity's action bar, when there is one. */
    static void apply(Activity activity, int state) {
        ActionBar bar = activity.getActionBar();
        if (bar == null) return;
        bar.setDisplayShowHomeEnabled(true);
        bar.setIcon(drawable(activity, state));
    }

    private static Drawable drawable(Context ctx, int state) {
        float density = ctx.getResources().getDisplayMetrics().density;
        int px = Math.max(16, Math.round(ICON_DP * density));
        int key = px * 4 + state; // state ∈ {0,1,2}
        Drawable d = cache.get(key);
        if (d == null) {
            d = new BitmapDrawable(ctx.getResources(), draw(px, state));
            cache.put(key, d);
        }
        return d;
    }

    private static Bitmap draw(int px, int state) {
        Bitmap bmp = Bitmap.createBitmap(px, px, Bitmap.Config.ARGB_8888);
        Canvas c = new Canvas(bmp);
        Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);

        p.setStyle(Paint.Style.FILL);
        p.setColor(TILE);
        float radius = px * 8f / 48f; // ic_launcher's 8dp corners on 48dp
        c.drawRoundRect(new RectF(0, 0, px, px), radius, radius, p);

        float badgeR = px * 0.16f;
        float ring = Math.max(2f, px * 0.045f);
        float cxy = px - badgeR - ring; // ring sits flush inside the corner
        p.setColor(BADGE_RING);
        c.drawCircle(cxy, cxy, badgeR + ring, p);
        p.setColor(badgeColor(state));
        c.drawCircle(cxy, cxy, badgeR, p);
        return bmp;
    }
}
