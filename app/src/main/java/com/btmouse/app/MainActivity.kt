package com.btmouse.app

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.view.KeyEvent
import android.view.WindowManager
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import androidx.fragment.app.FragmentActivity
import com.btmouse.app.connection.ConnectionCoordinator
import com.btmouse.app.data.HidConstants
import com.btmouse.app.data.InAppUpdateManager
import com.btmouse.app.data.SettingsRepository
import com.btmouse.app.sensors.AirMouseManager
import com.btmouse.app.ui.MainScreen
import com.btmouse.app.ui.theme.BtMouseTheme

// A FragmentActivity so the fingerprint prompt for phone unlock can show.
class MainActivity : FragmentActivity() {

    private lateinit var settingsRepository: SettingsRepository
    private lateinit var connectionCoordinator: ConnectionCoordinator
    private lateinit var airMouseManager: AirMouseManager
    private lateinit var updateManager: InAppUpdateManager

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        val volumeKey = event.keyCode == KeyEvent.KEYCODE_VOLUME_UP || event.keyCode == KeyEvent.KEYCODE_VOLUME_DOWN
        if (::settingsRepository.isInitialized && ::connectionCoordinator.isInitialized && volumeKey &&
            settingsRepository.mediaRemoteVisible.value && settingsRepository.presentationVolumeNavigation.value) {
            if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) {
                val key = if (event.keyCode == KeyEvent.KEYCODE_VOLUME_UP) HidConstants.KEY_PAGE_DOWN else HidConstants.KEY_PAGE_UP
                connectionCoordinator.sendKeyStroke(key, HidConstants.MODIFIER_NONE)
            }
            if (event.action == KeyEvent.ACTION_DOWN || event.action == KeyEvent.ACTION_UP) return true
        }
        return super.dispatchKeyEvent(event)
    }

    private val requestPermissionsLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { _ ->
        // Refresh Bluetooth state regardless of whether optional permissions
        // (such as POST_NOTIFICATIONS or BLUETOOTH_ADVERTISE) were denied.
        if (::connectionCoordinator.isInitialized) {
            connectionCoordinator.onPermissionsUpdated()
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()

        // Keep screen awake while using the touchpad
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        val app = application as BtMouseApplication
        settingsRepository = app.settingsRepository
        connectionCoordinator = app.connectionCoordinator
        airMouseManager = app.airMouseManager
        updateManager = app.updateManager

        // Ensure coordinator is initialized unconditionally
        connectionCoordinator.initialize()
        checkAndRequestPermissions()

        setContent {
            BtMouseTheme {
                MainScreen(
                    coordinator = connectionCoordinator,
                    airMouseManager = airMouseManager,
                    settings = settingsRepository,
                    updateManager = updateManager
                )
            }
        }
    }

    override fun onResume() {
        super.onResume()
        if (::connectionCoordinator.isInitialized) connectionCoordinator.onAppVisible()
        if (::updateManager.isInitialized) updateManager.onHostResumed()
    }

    private fun checkAndRequestPermissions() {
        val permissionsToRequest = mutableListOf<String>()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) {
                permissionsToRequest.add(Manifest.permission.BLUETOOTH_CONNECT)
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_SCAN) != PackageManager.PERMISSION_GRANTED) {
                permissionsToRequest.add(Manifest.permission.BLUETOOTH_SCAN)
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_ADVERTISE) != PackageManager.PERMISSION_GRANTED) {
                permissionsToRequest.add(Manifest.permission.BLUETOOTH_ADVERTISE)
            }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                permissionsToRequest.add(Manifest.permission.POST_NOTIFICATIONS)
            }
        }

        if (permissionsToRequest.isNotEmpty()) {
            requestPermissionsLauncher.launch(permissionsToRequest.toTypedArray())
        } else {
            connectionCoordinator.onPermissionsUpdated()
        }
    }

    override fun onPause() {
        super.onPause()
        // Stop sensor listener when app is paused to conserve battery
        airMouseManager.stop()
    }

    override fun onDestroy() {
        super.onDestroy()
        airMouseManager.stop()
        // Only tear down connections if the activity is finishing and background
        // session persistence is disabled.
        if (isFinishing && !isChangingConfigurations && !settingsRepository.backgroundSessionEnabled.value) {
            connectionCoordinator.cleanup()
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        // Android only allows reading the clipboard while this app has focus.
        if (hasFocus) com.btmouse.app.ecosystem.Ecosystem.pushClipboardIfNew()
    }
}
