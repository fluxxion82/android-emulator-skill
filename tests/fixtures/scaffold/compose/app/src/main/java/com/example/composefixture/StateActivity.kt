package com.example.composefixture

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawingPadding
import androidx.compose.material3.Checkbox
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextField
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.ExperimentalComposeUiApi
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.unit.dp

/**
 * State that survives a process death beside state that does not.
 *
 * Three controls, each with a stable resource id:
 *
 *   state_remember_field     text held by `remember`: gone with the process
 *   state_saveable_field     text held by `rememberSaveable`: saved and restored
 *   state_remember_checkbox  `checked` held by `remember`: gone with the process
 *
 * Not exported and not launched by component. [DefaultActivity] opens it when
 * it is started with `--ez open_state true`, so the task holds the launcher
 * activity at its root and this screen above it: what comes back after the
 * process is killed is a retained back stack, not a fresh launch of this
 * activity. Recorded as the `lifecycle_*` fixtures.
 */
class StateActivity : ComponentActivity() {
    @OptIn(ExperimentalComposeUiApi::class)
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            MaterialTheme {
                StateScreen(Modifier.semantics { testTagsAsResourceId = true })
            }
        }
    }
}

@Composable
private fun StateScreen(rootModifier: Modifier) {
    var forgotten by remember { mutableStateOf("") }
    var saved by rememberSaveable { mutableStateOf("") }
    var ticked by remember { mutableStateOf(false) }

    Column(
        modifier = rootModifier
            .fillMaxSize()
            .safeDrawingPadding()
            .padding(horizontal = 12.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(
            text = "State Screen",
            modifier = Modifier.testTag("state_title"),
        )
        TextField(
            value = forgotten,
            onValueChange = { forgotten = it },
            label = { Text("Held by remember") },
            singleLine = true,
            modifier = Modifier
                .fillMaxWidth()
                .testTag("state_remember_field"),
        )
        TextField(
            value = saved,
            onValueChange = { saved = it },
            label = { Text("Held by rememberSaveable") },
            singleLine = true,
            modifier = Modifier
                .fillMaxWidth()
                .testTag("state_saveable_field"),
        )
        Row(verticalAlignment = Alignment.CenterVertically) {
            Checkbox(
                checked = ticked,
                onCheckedChange = { ticked = it },
                modifier = Modifier.testTag("state_remember_checkbox"),
            )
            Text("Ticked, held by remember")
        }
    }
}
