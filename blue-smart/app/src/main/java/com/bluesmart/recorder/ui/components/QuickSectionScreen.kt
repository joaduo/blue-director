package com.bluesmart.recorder.ui.components

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.HorizontalDivider
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.blue.QuickPanel
import com.bluesmart.recorder.blue.QuickScreen
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.ui.blue.QuickSectionBlock
import com.bluesmart.recorder.ui.blue.rememberQuickSections
import com.bluesmart.recorder.ui.blue.setQuickShown

/**
 * A settings screen's scaffold: [screen]'s sections as collapsible
 * [QuickSectionBlock]s in one scrolling column. Each header carries two
 * pins: the gear mirrors the section into the Blue view's quick
 * settings, the SMS glyph into the SMS view's.
 */
@Composable
fun QuickSectionScreen(
    screen: QuickScreen,
    modifier: Modifier = Modifier,
    body: @Composable (QuickSection) -> Unit,
) {
    val context = LocalContext.current
    val quickBlue by rememberQuickSections(QuickPanel.BLUE)
    val quickSms by rememberQuickSections(QuickPanel.SMS)
    Column(
        verticalArrangement = Arrangement.spacedBy(12.dp),
        modifier = modifier
            .fillMaxSize()
            .verticalScroll(rememberScrollState())
            .padding(16.dp),
    ) {
        QuickSection.of(screen).forEachIndexed { index, section ->
            if (index > 0) HorizontalDivider()
            QuickSectionBlock(
                section = section,
                shownBlue = section in quickBlue,
                shownSms = section in quickSms,
                onToggle = { panel, shown -> setQuickShown(context, section, panel, shown) },
            ) {
                body(section)
            }
        }
    }
}
