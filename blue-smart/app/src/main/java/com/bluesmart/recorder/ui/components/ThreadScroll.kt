package com.bluesmart.recorder.ui.components

import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.MutableState
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner

/**
 * The chat views' "open lands on the newest message" contract: the list
 * state plus a flag armed once per view open — the screen's first
 * composition and every return from a stopped surface — and consumed by
 * the thread's instant jump.
 *
 * Remembered at screen level, above the quick-settings body swap: an
 * in-screen panel keeps the position and the flag alive, so closing the
 * panel is not an open and the thread keeps its exact position.
 */
class ThreadOpenScroll internal constructor(
    /** The thread's list state — hoisted so an in-screen swap keeps position. */
    val list: LazyListState,
    private val pending: MutableState<Boolean>,
) {
    /** Whether an instant jump to the end is still owed to an open. */
    val armed: Boolean get() = pending.value

    /** Re-arms the open jump when the thread's surface is re-entered. */
    fun arm() {
        pending.value = true
    }

    /** Jumps to [lastIndex] instantly, once per arm; no-op while the list is empty. */
    suspend fun consume(lastIndex: Int) {
        if (armed && lastIndex >= 0) {
            pending.value = false
            list.scrollToItem(lastIndex)
        }
    }
}

/**
 * The hoisted state: seeded on the newest row so the first composition
 * frames land at the bottom even before the armed jump runs (a restored
 * position is overridden by that jump anyway).
 */
@Composable
fun rememberThreadOpenScroll(itemCount: Int): ThreadOpenScroll {
    val list = rememberLazyListState(
        initialFirstVisibleItemIndex = (itemCount - 1).coerceAtLeast(0),
    )
    return remember { ThreadOpenScroll(list, mutableStateOf(true)) }
}

/**
 * Arms this scroll on each real stop→start of the thread's surface —
 * backgrounded app, locked screen. A raw transition observer rather than
 * LifecycleStartEffect: entering composition on an already-started surface
 * (the quick-settings panel closing) must not re-arm, only a genuine
 * stop→start does.
 */
@Composable
fun ThreadOpenScroll.ArmOnStart() {
    val lifecycleOwner = LocalLifecycleOwner.current
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_START) arm()
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }
}

/**
 * The follow-newest rule shared by both threads: near-bottom is within
 * [BOTTOM_FOLLOW_EDGE] rows of the end; nothing laid out counts as bottom.
 */
fun chatAtBottom(lastVisibleIndex: Int?, itemCount: Int): Boolean =
    lastVisibleIndex == null || lastVisibleIndex >= itemCount - BOTTOM_FOLLOW_EDGE

private const val BOTTOM_FOLLOW_EDGE = 3
