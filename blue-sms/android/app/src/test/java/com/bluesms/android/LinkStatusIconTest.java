package com.bluesms.android;

import static org.junit.Assert.assertEquals;

import org.junit.Test;

/** The badge's state → color mapping is the only logic worth a JVM test. */
public class LinkStatusIconTest {

    @Test
    public void connectedIsGreen() {
        assertEquals(LinkStatusIcon.GREEN,
                LinkStatusIcon.badgeColor(GatewayService.CONNECTED));
    }

    @Test
    public void connectingIsAmber() {
        assertEquals(LinkStatusIcon.AMBER,
                LinkStatusIcon.badgeColor(GatewayService.CONNECTING));
    }

    @Test
    public void downAndUnknownAreRed() {
        assertEquals(LinkStatusIcon.RED,
                LinkStatusIcon.badgeColor(GatewayService.DOWN));
        assertEquals(LinkStatusIcon.RED, LinkStatusIcon.badgeColor(-1));
        assertEquals(LinkStatusIcon.RED, LinkStatusIcon.badgeColor(99));
    }
}
