package com.btmouse.app.connection

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothHidDevice
import android.bluetooth.BluetoothHidDeviceAppSdpSettings
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.util.Log
import androidx.core.content.ContextCompat
import com.btmouse.app.data.HidConstants
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.util.concurrent.Executors

/**
 * Makes this phone a plain Bluetooth mouse and keyboard, with nothing installed on the PC.
 *
 * Android drops the registration as soon as the app leaves the foreground without a foreground
 * service, so it is renewed whenever the app returns, Bluetooth comes back on, or [keepRegistered]
 * says the link is still wanted.
 */
class BluetoothHidManager(
    private val context: Context,
    private val scope: CoroutineScope
) : InputConnection {

    private val tag = "BluetoothHidManager"

    private val bluetoothManager: BluetoothManager? =
        context.getSystemService(Context.BLUETOOTH_SERVICE) as? BluetoothManager
    val bluetoothAdapter: BluetoothAdapter? = bluetoothManager?.adapter

    @Volatile private var hidDevice: BluetoothHidDevice? = null
    @Volatile private var connectedDevice: BluetoothDevice? = null

    /** The device a connect is under way to, or waiting for the registration to finish. */
    @Volatile private var connectingDevice: BluetoothDevice? = null
    private var proxyRequested = false
    private var receiverRegistered = false
    private var registerJob: Job? = null
    private val executor = Executors.newSingleThreadExecutor()
    private val mouse = HidMouseReports()

    // Keystrokes go out one at a time: overlapping presses and releases would lose or swap letters.
    private val keyQueue = Channel<suspend () -> Unit>(Channel.UNLIMITED)

    /** Set by the coordinator: whether to renew the registration while the app is in the background. */
    var keepRegistered: () -> Boolean = { false }
    /** Set by the coordinator: a device has just finished pairing with this phone. */
    var onBonded: (BluetoothDevice) -> Unit = {}

    private val _isConnected = MutableStateFlow(false)
    override val isConnected: StateFlow<Boolean> = _isConnected.asStateFlow()

    private val _isAppRegistered = MutableStateFlow(false)
    val isAppRegistered: StateFlow<Boolean> = _isAppRegistered.asStateFlow()

    private val _statusMessage = MutableStateFlow("Bluetooth initializing...")
    override val statusMessage: StateFlow<String> = _statusMessage.asStateFlow()

    private val _connectedDeviceName = MutableStateFlow<String?>(null)
    override val connectedDeviceName: StateFlow<String?> = _connectedDeviceName.asStateFlow()

    private val _connectedAddress = MutableStateFlow<String?>(null)
    val connectedAddress: StateFlow<String?> = _connectedAddress.asStateFlow()

    private val _pairedDevices = MutableStateFlow<List<BluetoothDevice>>(emptyList())
    val pairedDevices: StateFlow<List<BluetoothDevice>> = _pairedDevices.asStateFlow()

    init {
        scope.launch(Dispatchers.IO) {
            for (send in keyQueue) {
                try {
                    send()
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    Log.e(tag, "Keystroke failed", e)
                }
            }
        }
    }

    private val bluetoothReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context?, intent: Intent?) {
            when (intent?.action) {
                BluetoothAdapter.ACTION_STATE_CHANGED -> when (intent.getIntExtra(BluetoothAdapter.EXTRA_STATE, -1)) {
                    BluetoothAdapter.STATE_ON -> scope.launch {
                        // Android usually hands the profile back by itself; ask again if it didn't.
                        delay(1500)
                        if (hidDevice == null) proxyRequested = false
                        initialize()
                    }
                    BluetoothAdapter.STATE_OFF -> {
                        clearConnection()
                        _isAppRegistered.value = false
                        _statusMessage.value = "Bluetooth is turned off. Please enable Bluetooth."
                    }
                }
                BluetoothDevice.ACTION_BOND_STATE_CHANGED -> {
                    refreshPairedDevices()
                    @Suppress("DEPRECATION")
                    val device: BluetoothDevice? = intent.getParcelableExtra(BluetoothDevice.EXTRA_DEVICE)
                    if (device != null &&
                        intent.getIntExtra(BluetoothDevice.EXTRA_BOND_STATE, -1) == BluetoothDevice.BOND_BONDED) {
                        onBonded(device)
                    }
                }
            }
        }
    }

    private fun clearConnection() {
        connectedDevice = null
        connectingDevice = null
        mouse.reset()
        _isConnected.value = false
        _connectedDeviceName.value = null
        _connectedAddress.value = null
    }

    private val hidCallback = object : BluetoothHidDevice.Callback() {
        override fun onAppStatusChanged(pluggedDevice: BluetoothDevice?, registered: Boolean) {
            super.onAppStatusChanged(pluggedDevice, registered)
            Log.d(tag, "HID App Status changed: registered=$registered")
            _isAppRegistered.value = registered
            if (registered) {
                _statusMessage.value = "HID Service Ready. Waiting for PC..."
                refreshPairedDevices()
                connectingDevice?.let { connectToDevice(it) }
            } else {
                clearConnection()
                _statusMessage.value = "Bluetooth mouse paused. Open Lanyard to start it again."
                if (keepRegistered()) registerHidApp(firstDelayMs = 1000)
            }
        }

        @SuppressLint("MissingPermission")
        override fun onConnectionStateChanged(device: BluetoothDevice?, state: Int) {
            super.onConnectionStateChanged(device, state)
            val devName = try { device?.name ?: device?.address ?: "PC" } catch (e: SecurityException) { "PC" }
            Log.d(tag, "Connection state changed: state=$state, device=$devName")

            when (state) {
                BluetoothProfile.STATE_CONNECTED -> {
                    mouse.reset()
                    connectedDevice = device
                    connectingDevice = null
                    _isConnected.value = true
                    _connectedDeviceName.value = devName
                    _connectedAddress.value = device?.address
                    _statusMessage.value = "Connected to $devName"
                }
                BluetoothProfile.STATE_CONNECTING -> {
                    _statusMessage.value = "Connecting to $devName..."
                }
                BluetoothProfile.STATE_DISCONNECTING -> {
                    _statusMessage.value = "Disconnecting..."
                }
                BluetoothProfile.STATE_DISCONNECTED -> {
                    val current = connectedDevice ?: connectingDevice
                    if (current == null || current == device) {
                        val neverConnected = connectedDevice == null && connectingDevice != null
                        clearConnection()
                        _statusMessage.value = if (neverConnected) "Couldn't reach $devName over Bluetooth" else "Disconnected"
                    }
                }
            }
        }

        override fun onGetReport(device: BluetoothDevice?, type: Byte, id: Byte, bufferSize: Int) {
            super.onGetReport(device, type, id, bufferSize)
            Log.d(tag, "onGetReport: type=$type, id=$id")
            if (id == HidConstants.REPORT_ID_MOUSE) {
                val emptyMouse = byteArrayOf(0, 0, 0, 0, 0)
                try {
                    hidDevice?.replyReport(device, type, id, emptyMouse)
                } catch (e: SecurityException) {
                    Log.e(tag, "SecurityException on replyReport", e)
                }
            }
        }
    }

    private val serviceListener = object : BluetoothProfile.ServiceListener {
        @SuppressLint("MissingPermission")
        override fun onServiceConnected(profile: Int, proxy: BluetoothProfile?) {
            if (profile == BluetoothProfile.HID_DEVICE) {
                Log.d(tag, "HID Profile proxy connected")
                hidDevice = proxy as? BluetoothHidDevice
                registerHidApp()
            }
        }

        override fun onServiceDisconnected(profile: Int) {
            if (profile == BluetoothProfile.HID_DEVICE) {
                Log.d(tag, "HID Profile proxy disconnected")
                hidDevice = null
                _isAppRegistered.value = false
                clearConnection()
            }
        }
    }

    /** Safe to call as often as needed: does only what is missing. */
    fun initialize() {
        registerReceiver()
        if (bluetoothAdapter == null) {
            _statusMessage.value = "Bluetooth is not supported on this device"
            return
        }

        if (!bluetoothAdapter.isEnabled) {
            _statusMessage.value = "Bluetooth is turned off. Please enable Bluetooth."
            return
        }

        if (hidDevice != null) {
            registerHidApp()
            return
        }
        if (proxyRequested) return
        try {
            proxyRequested = bluetoothAdapter.getProfileProxy(context, serviceListener, BluetoothProfile.HID_DEVICE)
            if (!proxyRequested) _statusMessage.value = "This phone can't act as a Bluetooth mouse"
        } catch (e: Exception) {
            Log.e(tag, "Failed to getProfileProxy", e)
            _statusMessage.value = "Error initializing HID profile: ${e.message}"
        }
    }

    private fun registerReceiver() {
        if (receiverRegistered) return
        val filter = IntentFilter(BluetoothAdapter.ACTION_STATE_CHANGED).apply {
            addAction(BluetoothDevice.ACTION_BOND_STATE_CHANGED)
        }
        // Exported, because the Bluetooth stack is not the system user. Only it can send these.
        runCatching {
            ContextCompat.registerReceiver(context, bluetoothReceiver, filter, ContextCompat.RECEIVER_EXPORTED)
            receiverRegistered = true
        }
    }

    /** Android refuses this for a moment while the app is coming to the foreground, so try a few times. */
    private fun registerHidApp(firstDelayMs: Long = 0) {
        if (_isAppRegistered.value || registerJob?.isActive == true) return
        registerJob = scope.launch {
            delay(firstDelayMs)
            repeat(5) {
                if (_isAppRegistered.value || !tryRegisterHidApp()) return@launch
                delay(1500)
            }
            if (!_isAppRegistered.value) {
                _statusMessage.value = "Couldn't start the Bluetooth mouse. This phone may not support it, or another app is using it."
            }
        }
    }

    /** False when trying again can't help. */
    @SuppressLint("MissingPermission")
    private fun tryRegisterHidApp(): Boolean {
        val hid = hidDevice ?: return false
        val sdp = BluetoothHidDeviceAppSdpSettings(
            "Lanyard",
            "Mouse and keyboard",
            "Lanyard",
            0xC0.toByte(), // Combo Keyboard/Mouse subclass
            HidConstants.HID_REPORT_DESCRIPTOR
        )
        return try {
            val result = hid.registerApp(sdp, null, null, executor, hidCallback)
            Log.d(tag, "registerApp result: $result")
            true
        } catch (e: SecurityException) {
            Log.e(tag, "SecurityException during registerApp", e)
            _statusMessage.value = "Bluetooth permission required"
            false
        } catch (e: Exception) {
            Log.e(tag, "Exception during registerApp", e)
            _statusMessage.value = "HID Registration error: ${e.message}"
            false
        }
    }

    /** What the PC lists this phone as when it searches for Bluetooth devices. */
    @SuppressLint("MissingPermission")
    fun phoneName(): String = try {
        bluetoothAdapter?.name.orEmpty()
    } catch (_: SecurityException) {
        ""
    }.ifBlank { "this phone" }

    @SuppressLint("MissingPermission")
    fun refreshPairedDevices() {
        try {
            val devices = bluetoothAdapter?.bondedDevices?.toList() ?: emptyList()
            _pairedDevices.value = devices
        } catch (e: SecurityException) {
            Log.e(tag, "SecurityException getting bonded devices", e)
        }
    }

    @SuppressLint("MissingPermission")
    fun connectToDevice(device: BluetoothDevice) {
        if (_isConnected.value && connectedDevice == device) return
        connectingDevice = device
        val hid = hidDevice
        if (hid == null || !_isAppRegistered.value) {
            // onAppStatusChanged picks this up once the phone is registered as a mouse.
            _statusMessage.value = "Starting the Bluetooth mouse..."
            initialize()
            return
        }
        try {
            val name = device.name ?: device.address
            _statusMessage.value = "Connecting to $name..."
            if (!hid.connect(device)) {
                connectingDevice = null
                _statusMessage.value = "Couldn't reach $name over Bluetooth"
            }
        } catch (e: SecurityException) {
            Log.e(tag, "SecurityException connecting to device", e)
            connectingDevice = null
            _statusMessage.value = "Bluetooth permission error"
        }
    }

    @SuppressLint("MissingPermission")
    fun disconnect() {
        val dev = connectedDevice ?: connectingDevice
        connectingDevice = null
        val hid = hidDevice ?: return
        if (dev == null) return
        try {
            hid.disconnect(dev)
        } catch (e: SecurityException) {
            Log.e(tag, "SecurityException disconnecting", e)
        }
    }

    @SuppressLint("MissingPermission")
    private fun sendMouseReport(report: ByteArray) {
        val dev = connectedDevice ?: return
        val hid = hidDevice ?: return
        try {
            hid.sendReport(dev, HidConstants.REPORT_ID_MOUSE.toInt(), report)
        } catch (e: SecurityException) {
            Log.e(tag, "SecurityException sending mouse report", e)
        }
    }

    override fun sendMouseMove(dx: Int, dy: Int, buttons: Int, vScroll: Int, hScroll: Int) {
        if (connectedDevice == null) return
        mouse.move(dx, dy, buttons, vScroll, hScroll).forEach { sendMouseReport(it) }
    }

    override fun sendMouseButton(buttons: Int) {
        if (connectedDevice == null) return
        sendMouseReport(mouse.buttons(buttons))
    }

    @SuppressLint("MissingPermission")
    override fun sendKeyPress(keyCode: Byte, modifiers: Byte) {
        val dev = connectedDevice ?: return
        val hid = hidDevice ?: return

        val report = byteArrayOf(
            modifiers,
            0x00,           // Reserved
            keyCode,
            0x00, 0x00, 0x00, 0x00, 0x00 // 6-key rollover slots
        )

        try {
            hid.sendReport(dev, HidConstants.REPORT_ID_KEYBOARD.toInt(), report)
        } catch (e: SecurityException) {
            Log.e(tag, "SecurityException sending keyboard report", e)
        }
    }

    @SuppressLint("MissingPermission")
    override fun sendKeyRelease(keyCode: Byte, modifiers: Byte) {
        val dev = connectedDevice ?: return
        val hid = hidDevice ?: return

        val report = byteArrayOf(
            modifiers,
            0x00,
            0x00, 0x00, 0x00, 0x00, 0x00, 0x00
        )

        try {
            hid.sendReport(dev, HidConstants.REPORT_ID_KEYBOARD.toInt(), report)
        } catch (e: SecurityException) {
            Log.e(tag, "SecurityException sending key release", e)
        }
    }

    override fun sendKeyStroke(keyCode: Byte, modifiers: Byte) {
        keyQueue.trySend {
            sendKeyPress(keyCode, modifiers)
            delay(15)
            sendKeyRelease(keyCode, HidConstants.MODIFIER_NONE)
            delay(5)
        }
    }

    @SuppressLint("MissingPermission")
    override fun sendMediaKey(usageCode: Int) {
        val dev = connectedDevice ?: return
        val hid = hidDevice ?: return

        keyQueue.trySend {
            val reportPress = byteArrayOf(
                (usageCode and 0xFF).toByte(),
                ((usageCode shr 8) and 0xFF).toByte()
            )
            val reportRelease = byteArrayOf(0x00, 0x00)

            try {
                hid.sendReport(dev, HidConstants.REPORT_ID_CONSUMER.toInt(), reportPress)
                delay(30)
                hid.sendReport(dev, HidConstants.REPORT_ID_CONSUMER.toInt(), reportRelease)
            } catch (e: SecurityException) {
                Log.e(tag, "SecurityException sending media key", e)
            }
        }
    }

    override fun sendText(text: String) {
        keyQueue.trySend {
            for (char in text) {
                val hidPair = HidConstants.charToHid(char)
                if (hidPair != null) {
                    sendKeyPress(hidPair.second, hidPair.first)
                    delay(12)
                    sendKeyRelease(hidPair.second, HidConstants.MODIFIER_NONE)
                    delay(12)
                }
            }
        }
    }

    @SuppressLint("MissingPermission")
    fun cleanup() {
        registerJob?.cancel()
        if (receiverRegistered) {
            runCatching { context.unregisterReceiver(bluetoothReceiver) }
            receiverRegistered = false
        }
        try {
            hidDevice?.let { hid ->
                hid.unregisterApp()
                bluetoothAdapter?.closeProfileProxy(BluetoothProfile.HID_DEVICE, hid)
            }
        } catch (e: SecurityException) {
            Log.e(tag, "SecurityException during cleanup", e)
        }
        hidDevice = null
        proxyRequested = false
        _isAppRegistered.value = false
        clearConnection()
    }
}
