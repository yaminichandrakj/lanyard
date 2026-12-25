package com.btmouse.app.ui.screens

import android.app.Activity
import android.bluetooth.BluetoothAdapter
import android.content.Intent
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.btmouse.app.connection.ConnectionCoordinator
import com.btmouse.app.data.SettingsRepository
import com.btmouse.app.ui.components.Caption
import com.btmouse.app.ui.components.PanelCard
import com.btmouse.app.ui.components.PillButton
import com.btmouse.app.ui.components.PillStyle
import com.btmouse.app.ui.theme.AccentAmber
import com.btmouse.app.ui.theme.OnInk

private const val DISCOVERABLE_SECONDS = 180

/** Use the phone as a Bluetooth mouse and keyboard with nothing installed on the computer. */
@Composable
fun DirectMouseCard(coordinator: ConnectionCoordinator, settings: SettingsRepository) {
    val hid = coordinator.bluetoothHidManager
    val address by settings.directPcAddress.collectAsState()
    val name by settings.directPcName.collectAsState()
    val connected by hid.isConnected.collectAsState()
    val status by hid.statusMessage.collectAsState()
    val pairing by coordinator.directPairing.collectAsState()
    var problem by remember { mutableStateOf<String?>(null) }

    val discoverable = rememberLauncherForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        if (result.resultCode == Activity.RESULT_CANCELED) {
            coordinator.stopDirectPairing()
            problem = "The computer can only find this phone if you allow it to be visible."
        }
    }

    fun startPairing() {
        problem = null
        coordinator.startDirectPairing()
        try {
            discoverable.launch(
                Intent(BluetoothAdapter.ACTION_REQUEST_DISCOVERABLE)
                    .putExtra(BluetoothAdapter.EXTRA_DISCOVERABLE_DURATION, DISCOVERABLE_SECONDS)
            )
        } catch (_: SecurityException) {
            coordinator.stopDirectPairing()
            problem = "Allow Nearby devices for Lanyard in Android's app settings, then try again."
        } catch (_: android.content.ActivityNotFoundException) {
            problem = "Open Bluetooth settings on this phone and keep that screen open so the computer can find it."
        }
    }

    PanelCard {
        Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text("Use without the PC app", color = OnInk, fontSize = 16.sp, fontWeight = FontWeight.Medium)
            when {
                pairing -> {
                    Caption(
                        "On the computer, open Bluetooth settings, choose Add device › Bluetooth, and pick " +
                            "\"${hid.phoneName()}\". Accept the code on both screens."
                    )
                    Caption(status)
                    PillButton("Cancel", { coordinator.stopDirectPairing() }, style = PillStyle.Outline)
                }
                address.isNotBlank() -> {
                    Caption("${name.ifBlank { "Your computer" }} · ${if (connected) "connected as a Bluetooth mouse and keyboard" else status}")
                    if (!connected) {
                        Caption(
                            "Won't connect? Remove this phone from the computer's Bluetooth list, and the computer " +
                                "from this phone's, then pair again."
                        )
                        PillButton("Connect", { coordinator.connectSavedPc() }, Modifier.fillMaxWidth(), style = PillStyle.Primary)
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        PillButton("Pair again", { startPairing() }, Modifier.weight(1f), style = PillStyle.Outline)
                        PillButton("Forget", { coordinator.forgetDirectPc() }, Modifier.weight(1f), style = PillStyle.Outline)
                    }
                }
                else -> {
                    Caption(
                        "Trackpad, air mouse, keyboard, media and slide controls over Bluetooth. Nothing to install on " +
                            "the computer. Screen view, cameras, files and PC stats still need Lanyard for PC."
                    )
                    PillButton("Pair over Bluetooth", { startPairing() }, Modifier.fillMaxWidth(), style = PillStyle.Primary)
                }
            }
            problem?.let { Caption(it, color = AccentAmber) }
        }
    }
}

/** Shown in place of tabs that only work with the PC app while the phone is a plain Bluetooth mouse. */
@Composable
fun NeedsPcApp(what: String, onConnect: () -> Unit) {
    Column(
        Modifier.fillMaxSize().padding(horizontal = 32.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp, Alignment.CenterVertically),
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        Text("$what Lanyard for PC", color = OnInk, fontSize = 18.sp, fontWeight = FontWeight.Medium)
        Caption("You're connected as a Bluetooth mouse and keyboard. Control, Keyboard and Media work as they are.")
        PillButton("Connect to the PC app", onConnect, style = PillStyle.Outline)
    }
}
