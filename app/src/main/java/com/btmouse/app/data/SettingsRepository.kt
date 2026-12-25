package com.btmouse.app.data

import android.content.Context
import android.content.SharedPreferences
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

enum class ConnectionMode {
    BLUETOOTH,
    WIFI,
    REMOTE_WAN
}

class SettingsRepository(context: Context) {

    private val prefs: SharedPreferences = context.getSharedPreferences("bt_mouse_prefs", Context.MODE_PRIVATE)

    private val _pointerSpeed = MutableStateFlow(prefs.getFloat(KEY_POINTER_SPEED, 1.2f))
    val pointerSpeed: StateFlow<Float> = _pointerSpeed.asStateFlow()

    private val _scrollSpeed = MutableStateFlow(prefs.getFloat(KEY_SCROLL_SPEED, 1.0f))
    val scrollSpeed: StateFlow<Float> = _scrollSpeed.asStateFlow()

    private val _invertScroll = MutableStateFlow(prefs.getBoolean(KEY_INVERT_SCROLL, false))
    val invertScroll: StateFlow<Boolean> = _invertScroll.asStateFlow()

    private val _tapToClick = MutableStateFlow(prefs.getBoolean(KEY_TAP_TO_CLICK, true))
    val tapToClick: StateFlow<Boolean> = _tapToClick.asStateFlow()

    private val _hapticFeedback = MutableStateFlow(prefs.getBoolean(KEY_HAPTIC, true))
    val hapticFeedback: StateFlow<Boolean> = _hapticFeedback.asStateFlow()

    // Keyboard tab: send each keystroke as you type (true) or the whole line on Send (false).
    private val _liveTyping = MutableStateFlow(prefs.getBoolean(KEY_LIVE_TYPING, true))
    val liveTyping: StateFlow<Boolean> = _liveTyping.asStateFlow()

    private val _airMouseSensitivity = MutableStateFlow(prefs.getFloat(KEY_AIR_MOUSE_SENSITIVITY, 18.0f))
    val airMouseSensitivity: StateFlow<Float> = _airMouseSensitivity.asStateFlow()

    private val _wifiHost = MutableStateFlow(prefs.getString(KEY_WIFI_HOST, "192.168.1.100") ?: "192.168.1.100")
    val wifiHost: StateFlow<String> = _wifiHost.asStateFlow()

    private val _wifiPort = MutableStateFlow(prefs.getInt(KEY_WIFI_PORT, 53530))
    val wifiPort: StateFlow<Int> = _wifiPort.asStateFlow()

    private val _serverPin = MutableStateFlow(prefs.getString(KEY_SERVER_PIN, "") ?: "")
    val serverPin: StateFlow<String> = _serverPin.asStateFlow()

    private val _wanUrl = MutableStateFlow(prefs.getString(KEY_WAN_URL, "") ?: "")
    val wanUrl: StateFlow<String> = _wanUrl.asStateFlow()

    private val _wanToken = MutableStateFlow(prefs.getString(KEY_WAN_TOKEN, "") ?: "")
    val wanToken: StateFlow<String> = _wanToken.asStateFlow()

    private val _laptopPin = MutableStateFlow(prefs.getString(KEY_LAPTOP_PIN, "") ?: "")
    val laptopPin: StateFlow<String> = _laptopPin.asStateFlow()

    // The paired PC's name: shown on the Connect screen and used to pick it from bonded Bluetooth devices.
    private val _pcName = MutableStateFlow(prefs.getString(KEY_PC_NAME, "") ?: "")
    val pcName: StateFlow<String> = _pcName.asStateFlow()

    // Bluetooth address of the paired PC, set when the user taps it once in the Bluetooth list.
    private val _pcBluetoothAddress = MutableStateFlow(prefs.getString(KEY_PC_BT_ADDRESS, "") ?: "")
    val pcBluetoothAddress: StateFlow<String> = _pcBluetoothAddress.asStateFlow()

    fun setPcBluetoothAddress(address: String) {
        _pcBluetoothAddress.value = address
        prefs.edit().putString(KEY_PC_BT_ADDRESS, address).apply()
    }

    // A PC this phone drives as a plain Bluetooth mouse and keyboard, with no PC app.
    private val _directPcAddress = MutableStateFlow(prefs.getString(KEY_DIRECT_PC_ADDRESS, "") ?: "")
    val directPcAddress: StateFlow<String> = _directPcAddress.asStateFlow()

    private val _directPcName = MutableStateFlow(prefs.getString(KEY_DIRECT_PC_NAME, "") ?: "")
    val directPcName: StateFlow<String> = _directPcName.asStateFlow()

    fun setDirectPc(address: String, name: String) {
        _directPcAddress.value = address
        _directPcName.value = name
        prefs.edit().putString(KEY_DIRECT_PC_ADDRESS, address).putString(KEY_DIRECT_PC_NAME, name).apply()
    }

    // WAN rendezvous: where to look up the PC's current tunnel URL, and the key to verify it.
    private val _rvWorker = MutableStateFlow(prefs.getString(KEY_RV_WORKER, "") ?: "")
    val rvWorker: StateFlow<String> = _rvWorker.asStateFlow()

    // The PC's last known internet address, used when the lookup above can't be asked.
    private val _tunnelUrl = MutableStateFlow(prefs.getString(KEY_TUNNEL_URL, "") ?: "")
    val tunnelUrl: StateFlow<String> = _tunnelUrl.asStateFlow()

    /** False once the PC said its Internet access switch is off. */
    private val _pcInternetOn = MutableStateFlow(prefs.getBoolean(KEY_PC_INTERNET_ON, true))
    val pcInternetOn: StateFlow<Boolean> = _pcInternetOn.asStateFlow()

    fun setTunnelUrl(url: String) {
        if (url == _tunnelUrl.value) return
        _tunnelUrl.value = url
        prefs.edit().putString(KEY_TUNNEL_URL, url).apply()
    }

    /**
     * The PC told us, inside an encrypted session, how to reach it over the internet. This is
     * how a phone that paired before internet access was set up, by PIN, or through another
     * phone's code gets these details without scanning again.
     */
    fun saveInternetInfo(info: com.btmouse.app.connection.InternetInfo) {
        if (info.on != _pcInternetOn.value) {
            _pcInternetOn.value = info.on
            prefs.edit().putBoolean(KEY_PC_INTERNET_ON, info.on).apply()
        }
        if (info.hasLookup &&
            (info.worker != _rvWorker.value || info.id != _rvId.value || info.pub != _rvPub.value)) {
            setRendezvous(info.worker, info.id, info.pub)
        }
        if (info.url.isNotEmpty()) setTunnelUrl(info.url)
    }

    // Worker that runs the family relay. Kept apart from rvWorker so forgetting the PC
    // doesn't cut phones off from each other; the PC or a PIN-paired phone hands it over.
    private val _relayUrl = MutableStateFlow(prefs.getString(KEY_RELAY_URL, "") ?: "")
    val relayUrl: StateFlow<String> = _relayUrl.asStateFlow()

    fun setRelayUrl(url: String) {
        val clean = url.trim().trimEnd('/')
        if (clean == _relayUrl.value || (clean.isNotEmpty() && !clean.startsWith("https://"))) return
        _relayUrl.value = clean
        prefs.edit().putString(KEY_RELAY_URL, clean).apply()
    }

    // Reach family phones on other networks through the relay.
    // Let this phone's other devices browse and copy its photos and videos (off until turned on).
    private val _shareGallery = MutableStateFlow(prefs.getBoolean(KEY_SHARE_GALLERY, false))
    val shareGallery: StateFlow<Boolean> = _shareGallery.asStateFlow()

    fun setShareGallery(value: Boolean) {
        _shareGallery.value = value
        prefs.edit().putBoolean(KEY_SHARE_GALLERY, value).apply()
    }

    // Send copies made in other apps by themselves (Lanyard control notices the copy).
    private val _catchCopies = MutableStateFlow(prefs.getBoolean(KEY_CATCH_COPIES, true))
    val catchCopies: StateFlow<Boolean> = _catchCopies.asStateFlow()

    fun setCatchCopies(value: Boolean) {
        _catchCopies.value = value
        prefs.edit().putBoolean(KEY_CATCH_COPIES, value).apply()
    }

    private val _internetRelay = MutableStateFlow(prefs.getBoolean(KEY_INTERNET_RELAY, true))
    val internetRelay: StateFlow<Boolean> = _internetRelay.asStateFlow()

    fun setInternetRelay(value: Boolean) {
        _internetRelay.value = value
        prefs.edit().putBoolean(KEY_INTERNET_RELAY, value).apply()
    }

    private val _rvId = MutableStateFlow(prefs.getString(KEY_RV_ID, "") ?: "")
    val rvId: StateFlow<String> = _rvId.asStateFlow()

    private val _rvPub = MutableStateFlow(prefs.getString(KEY_RV_PUB, "") ?: "")
    val rvPub: StateFlow<String> = _rvPub.asStateFlow()

    private val _customAppsJson = MutableStateFlow(prefs.getString(KEY_CUSTOM_APPS, "[]") ?: "[]")
    val customAppsJson: StateFlow<String> = _customAppsJson.asStateFlow()

    private val _presentationVolumeNavigation = MutableStateFlow(prefs.getBoolean(KEY_PRESENTATION_VOLUME_NAVIGATION, false))
    val presentationVolumeNavigation: StateFlow<Boolean> = _presentationVolumeNavigation.asStateFlow()

    private val _mediaRemoteVisible = MutableStateFlow(false)
    val mediaRemoteVisible: StateFlow<Boolean> = _mediaRemoteVisible.asStateFlow()

    private val _connectionMode = MutableStateFlow(
        try {
            ConnectionMode.valueOf(prefs.getString(KEY_CONNECTION_MODE, ConnectionMode.BLUETOOTH.name) ?: ConnectionMode.BLUETOOTH.name)
        } catch (e: Exception) {
            ConnectionMode.BLUETOOTH
        }
    )
    val connectionMode: StateFlow<ConnectionMode> = _connectionMode.asStateFlow()

    private val _autoReconnect = MutableStateFlow(prefs.getBoolean(KEY_AUTO_RECONNECT, true))
    val autoReconnect: StateFlow<Boolean> = _autoReconnect.asStateFlow()

    private val _backgroundSessionEnabled = MutableStateFlow(prefs.getBoolean(KEY_BACKGROUND_SESSION_ENABLED, true))
    val backgroundSessionEnabled: StateFlow<Boolean> = _backgroundSessionEnabled.asStateFlow()

    private val _failoverEnabled = MutableStateFlow(prefs.getBoolean(KEY_FAILOVER_ENABLED, true))
    val failoverEnabled: StateFlow<Boolean> = _failoverEnabled.asStateFlow()

    // Ecosystem: stay connected in the background, let other devices drive this one, share the clipboard.
    private val _stayConnected = MutableStateFlow(prefs.getBoolean(KEY_STAY_CONNECTED, true))
    val stayConnected: StateFlow<Boolean> = _stayConnected.asStateFlow()

    private val _allowRemoteControl = MutableStateFlow(prefs.getBoolean(KEY_ALLOW_REMOTE_CONTROL, true))
    val allowRemoteControl: StateFlow<Boolean> = _allowRemoteControl.asStateFlow()

    private val _clipboardSync = MutableStateFlow(prefs.getBoolean(KEY_CLIPBOARD_SYNC, true))
    val clipboardSync: StateFlow<Boolean> = _clipboardSync.asStateFlow()

    private val _setupDone = MutableStateFlow(prefs.getBoolean(KEY_SETUP_DONE, false))
    /** The first-run guide was finished or skipped. */
    val setupDone: StateFlow<Boolean> = _setupDone.asStateFlow()

    fun setSetupDone(done: Boolean) {
        _setupDone.value = done
        prefs.edit().putBoolean(KEY_SETUP_DONE, done).apply()
    }

    private val _smoothMirroring = MutableStateFlow(prefs.getBoolean(KEY_SMOOTH_MIRRORING, true))
    /** Ask for H.264 video when mirroring another phone or tablet; falls back to pictures by itself. */
    val smoothMirroring: StateFlow<Boolean> = _smoothMirroring.asStateFlow()

    fun setSmoothMirroring(enabled: Boolean) {
        _smoothMirroring.value = enabled
        prefs.edit().putBoolean(KEY_SMOOTH_MIRRORING, enabled).apply()
    }

    fun setStayConnected(enabled: Boolean) {
        _stayConnected.value = enabled
        prefs.edit().putBoolean(KEY_STAY_CONNECTED, enabled).apply()
    }

    fun setAllowRemoteControl(enabled: Boolean) {
        _allowRemoteControl.value = enabled
        prefs.edit().putBoolean(KEY_ALLOW_REMOTE_CONTROL, enabled).apply()
    }

    fun setClipboardSync(enabled: Boolean) {
        _clipboardSync.value = enabled
        prefs.edit().putBoolean(KEY_CLIPBOARD_SYNC, enabled).apply()
    }

    fun setAutoReconnect(enabled: Boolean) {
        _autoReconnect.value = enabled
        prefs.edit().putBoolean(KEY_AUTO_RECONNECT, enabled).apply()
    }

    fun setBackgroundSessionEnabled(enabled: Boolean) {
        _backgroundSessionEnabled.value = enabled
        prefs.edit().putBoolean(KEY_BACKGROUND_SESSION_ENABLED, enabled).apply()
    }

    fun setFailoverEnabled(enabled: Boolean) {
        _failoverEnabled.value = enabled
        prefs.edit().putBoolean(KEY_FAILOVER_ENABLED, enabled).apply()
    }

    fun setPointerSpeed(value: Float) {
        _pointerSpeed.value = value
        prefs.edit().putFloat(KEY_POINTER_SPEED, value).apply()
    }

    fun setScrollSpeed(value: Float) {
        _scrollSpeed.value = value
        prefs.edit().putFloat(KEY_SCROLL_SPEED, value).apply()
    }

    fun setInvertScroll(value: Boolean) {
        _invertScroll.value = value
        prefs.edit().putBoolean(KEY_INVERT_SCROLL, value).apply()
    }

    fun setTapToClick(value: Boolean) {
        _tapToClick.value = value
        prefs.edit().putBoolean(KEY_TAP_TO_CLICK, value).apply()
    }

    fun setHapticFeedback(value: Boolean) {
        _hapticFeedback.value = value
        prefs.edit().putBoolean(KEY_HAPTIC, value).apply()
    }

    fun setLiveTyping(value: Boolean) {
        _liveTyping.value = value
        prefs.edit().putBoolean(KEY_LIVE_TYPING, value).apply()
    }

    fun setAirMouseSensitivity(value: Float) {
        _airMouseSensitivity.value = value
        prefs.edit().putFloat(KEY_AIR_MOUSE_SENSITIVITY, value).apply()
    }

    fun setWifiHost(value: String) {
        _wifiHost.value = value
        prefs.edit().putString(KEY_WIFI_HOST, value).apply()
    }

    fun setWifiPort(value: Int) {
        _wifiPort.value = value
        prefs.edit().putInt(KEY_WIFI_PORT, value).apply()
    }

    fun setServerPin(value: String) {
        _serverPin.value = value.trim()
        prefs.edit().putString(KEY_SERVER_PIN, value.trim()).apply()
    }

    fun setWanUrl(value: String) {
        _wanUrl.value = value
        prefs.edit().putString(KEY_WAN_URL, value).apply()
    }

    fun setWanToken(value: String) {
        _wanToken.value = value
        prefs.edit().putString(KEY_WAN_TOKEN, value).apply()
    }

    fun setLaptopPin(value: String) {
        _laptopPin.value = value
        prefs.edit().putString(KEY_LAPTOP_PIN, value).apply()
    }

    /** Everything one pairing QR carries, saved together. */
    fun savePairedPc(name: String, host: String, port: Int, pin: String, wsUrl: String) {
        _pcName.value = name
        _wifiHost.value = host
        _wifiPort.value = port
        _serverPin.value = pin
        _wanToken.value = pin
        _wanUrl.value = wsUrl
        prefs.edit()
            .putString(KEY_PC_NAME, name)
            .putString(KEY_WIFI_HOST, host)
            .putInt(KEY_WIFI_PORT, port)
            .putString(KEY_SERVER_PIN, pin)
            .putString(KEY_WAN_TOKEN, pin)
            .putString(KEY_WAN_URL, wsUrl)
            .apply()
    }

    /** New PIN after the user changed it on the PC; everything else about the pairing stays. */
    fun setPairingPin(pin: String) {
        _serverPin.value = pin
        _wanToken.value = pin
        prefs.edit().putString(KEY_SERVER_PIN, pin).putString(KEY_WAN_TOKEN, pin).apply()
    }

    fun forgetPairedPc() {
        savePairedPc(name = "", host = "", port = 53530, pin = "", wsUrl = "")
        setRendezvous("", "", "")
        setTunnelUrl("")
        setPcBluetoothAddress("")
    }

    fun setRendezvous(worker: String, id: String, pub: String) {
        _rvWorker.value = worker
        _rvId.value = id
        _rvPub.value = pub
        prefs.edit()
            .putString(KEY_RV_WORKER, worker)
            .putString(KEY_RV_ID, id)
            .putString(KEY_RV_PUB, pub)
            .apply()
    }

    fun setCustomAppsJson(value: String) {
        _customAppsJson.value = value
        prefs.edit().putString(KEY_CUSTOM_APPS, value).apply()
    }

    fun setPresentationVolumeNavigation(enabled: Boolean) {
        _presentationVolumeNavigation.value = enabled
        prefs.edit().putBoolean(KEY_PRESENTATION_VOLUME_NAVIGATION, enabled).apply()
    }

    fun setMediaRemoteVisible(visible: Boolean) {
        _mediaRemoteVisible.value = visible
    }

    fun setConnectionMode(mode: ConnectionMode) {
        _connectionMode.value = mode
        prefs.edit().putString(KEY_CONNECTION_MODE, mode.name).apply()
    }

    companion object {
        private const val KEY_POINTER_SPEED = "pointer_speed"
        private const val KEY_SCROLL_SPEED = "scroll_speed"
        private const val KEY_INVERT_SCROLL = "invert_scroll"
        private const val KEY_TAP_TO_CLICK = "tap_to_click"
        private const val KEY_HAPTIC = "haptic_feedback"
        private const val KEY_LIVE_TYPING = "live_typing"
        private const val KEY_AIR_MOUSE_SENSITIVITY = "air_mouse_sensitivity"
        private const val KEY_WIFI_HOST = "wifi_host"
        private const val KEY_WIFI_PORT = "wifi_port"
        private const val KEY_SERVER_PIN = "server_pin"
        private const val KEY_WAN_URL = "wan_url"
        private const val KEY_WAN_TOKEN = "wan_token"
        private const val KEY_LAPTOP_PIN = "laptop_pin"
        private const val KEY_PC_NAME = "pc_name"
        private const val KEY_PC_BT_ADDRESS = "pc_bt_address"
        private const val KEY_DIRECT_PC_ADDRESS = "direct_pc_address"
        private const val KEY_DIRECT_PC_NAME = "direct_pc_name"
        private const val KEY_RV_WORKER = "rv_worker"
        private const val KEY_TUNNEL_URL = "tunnel_url"
        private const val KEY_PC_INTERNET_ON = "pc_internet_on"
        private const val KEY_RELAY_URL = "relay_url"
        private const val KEY_INTERNET_RELAY = "internet_relay"
        private const val KEY_CATCH_COPIES = "catch_copies"
        private const val KEY_SHARE_GALLERY = "share_gallery"
        private const val KEY_RV_ID = "rv_id"
        private const val KEY_RV_PUB = "rv_pub"
        private const val KEY_CUSTOM_APPS = "custom_apps"
        private const val KEY_PRESENTATION_VOLUME_NAVIGATION = "presentation_volume_navigation"
        private const val KEY_CONNECTION_MODE = "connection_mode"
        private const val KEY_AUTO_RECONNECT = "auto_reconnect"
        private const val KEY_BACKGROUND_SESSION_ENABLED = "background_session_enabled"
        private const val KEY_FAILOVER_ENABLED = "failover_enabled"
        private const val KEY_STAY_CONNECTED = "stay_connected"
        private const val KEY_SETUP_DONE = "setup_done_v18"
        private const val KEY_SMOOTH_MIRRORING = "smooth_mirroring"
        private const val KEY_ALLOW_REMOTE_CONTROL = "allow_remote_control"
        private const val KEY_CLIPBOARD_SYNC = "clipboard_sync"
    }
}
