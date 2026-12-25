package com.btmouse.app.data

import android.content.Context
import android.content.Intent
import android.content.ClipData
import android.net.Uri
import android.os.Build
import android.provider.Settings
import android.util.Log
import androidx.core.content.FileProvider
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.withContext
import java.io.File
import java.io.FileOutputStream
import java.security.MessageDigest
import java.net.HttpURLConnection
import java.net.URL

data class ReleaseInfo(
    val tagName: String,
    val releaseName: String,
    val releaseNotes: String,
    val downloadUrl: String,
    val apkSize: Long = 0L,
    val sha256: String? = null,
    /** Tried in order when [downloadUrl] does not work. */
    val backupUrls: List<String> = emptyList()
)

sealed class UpdateState {
    object Idle : UpdateState()
    object Checking : UpdateState()
    object NoUpdateAvailable : UpdateState()
    data class UpdateAvailable(val release: ReleaseInfo) : UpdateState()
    data class Downloading(val progress: Float, val downloadedMb: Float, val totalMb: Float) : UpdateState()
    data class ReadyToInstall(val apkFile: File) : UpdateState()
    data class Error(val message: String) : UpdateState()
}

class InAppUpdateManager(private val context: Context) {

    private val tag = "InAppUpdateManager"
    private var awaitingInstallPermission = false
    val currentVersion: String
        get() = try {
            val pInfo = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                context.packageManager.getPackageInfo(context.packageName, android.content.pm.PackageManager.PackageInfoFlags.of(0))
            } else {
                @Suppress("DEPRECATION")
                context.packageManager.getPackageInfo(context.packageName, 0)
            }
            pInfo.versionName?.removeSuffix("-debug") ?: "1.2.0"
        } catch (e: Exception) {
            "1.2.0"
        }

    fun openDownloadInBrowser(url: String) {
        try {
            val intent = Intent(Intent.ACTION_VIEW, Uri.parse(url)).apply {
                flags = Intent.FLAG_ACTIVITY_NEW_TASK
            }
            context.startActivity(intent)
        } catch (e: Exception) {
            Log.e(tag, "Failed to open browser", e)
        }
    }

    private val _updateState = MutableStateFlow<UpdateState>(UpdateState.Idle)
    val updateState: StateFlow<UpdateState> = _updateState.asStateFlow()

    suspend fun checkForUpdates(): UpdateState = withContext(Dispatchers.IO) {
        _updateState.value = UpdateState.Checking
        try {
            var newest: ReleaseInfo? = null
            var answered = false
            var problem: Exception? = null
            for (source in ReleaseFeed.SOURCES) {
                try {
                    val release = ReleaseFeed.parse(read(source))
                    answered = true
                    if (release != null && ReleaseFeed.isNewer(release.tagName, currentVersion)) {
                        newest = release
                        break
                    }
                } catch (e: Exception) {
                    Log.w(tag, "No answer from ${Uri.parse(source).host}: ${e.message}")
                    problem = e
                }
            }
            _updateState.value = when {
                newest != null -> UpdateState.UpdateAvailable(newest)
                answered -> UpdateState.NoUpdateAvailable
                else -> UpdateState.Error("Couldn't check for updates: ${problem?.message}")
            }
            _updateState.value
        } catch (e: Exception) {
            Log.e(tag, "Error checking for updates", e)
            _updateState.value = UpdateState.Error(e.message ?: "Failed to check for updates")
            _updateState.value
        }
    }

    private fun read(address: String): String {
        val connection = (URL(address).openConnection() as HttpURLConnection).apply {
            connectTimeout = 8000
            readTimeout = 8000
            setRequestProperty("Accept", "application/vnd.github.v3+json, application/json")
            setRequestProperty("User-Agent", "Lanyard-Android-App")
        }
        try {
            check(connection.responseCode == 200) { "HTTP ${connection.responseCode}" }
            return connection.inputStream.bufferedReader().use { it.readText() }
        } finally {
            connection.disconnect()
        }
    }

    suspend fun downloadAndInstall(release: ReleaseInfo) = withContext(Dispatchers.IO) {
        var problem: Exception? = null
        for (url in listOf(release.downloadUrl) + release.backupUrls) {
            try {
                download(release, url)
                return@withContext
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (e: Exception) {
                Log.w(tag, "No file from ${Uri.parse(url).host}", e)
                problem = e
            }
        }
        _updateState.value = UpdateState.Error("Download failed: ${problem?.message}")
    }

    /** Throws when this address doesn't deliver the right file, so the next one can be tried. */
    private suspend fun download(release: ReleaseInfo, address: String) {
        val updatesDir = File(context.cacheDir, "updates").apply { mkdirs() }
        val apkFile = File(updatesDir, "Lanyard-${release.tagName}.apk")
        val partialFile = File(updatesDir, "Lanyard-${release.tagName}.apk.part")

        val url = URL(address)
        val connection = (url.openConnection() as HttpURLConnection).apply {
            connectTimeout = 15000
            readTimeout = 15000
            instanceFollowRedirects = true
        }

        try {
            val responseCode = connection.responseCode
            if (responseCode !in 200..299) {
                throw IllegalStateException("APK download failed (HTTP $responseCode)")
            }
            val totalBytes = if (connection.contentLengthLong > 0) connection.contentLengthLong else release.apkSize
            var downloadedBytes = 0L
            val digest = MessageDigest.getInstance("SHA-256")
            connection.inputStream.use { input ->
                FileOutputStream(partialFile).use { output ->
                    val buffer = ByteArray(32 * 1024)
                    while (true) {
                        val bytesRead = input.read(buffer)
                        if (bytesRead < 0) break
                        output.write(buffer, 0, bytesRead)
                        digest.update(buffer, 0, bytesRead)
                        downloadedBytes += bytesRead

                        if (totalBytes > 0) {
                            val progress = downloadedBytes.toFloat() / totalBytes
                            val downloadedMb = downloadedBytes / (1024f * 1024f)
                            val totalMb = totalBytes / (1024f * 1024f)
                            _updateState.value = UpdateState.Downloading(progress.coerceIn(0f, 1f), downloadedMb, totalMb)
                        }
                    }
                    output.fd.sync()
                }
            }
            if (downloadedBytes == 0L || (totalBytes > 0 && downloadedBytes != totalBytes)) {
                throw IllegalStateException("The APK download was incomplete. Please retry.")
            }
            if (release.sha256 != null && !digest.digest().joinToString("") { "%02x".format(it.toInt() and 0xff) }
                    .equals(release.sha256, ignoreCase = true)) {
                throw IllegalStateException("The downloaded APK failed its SHA-256 integrity check. Please retry.")
            }
            validateDownloadedApk(partialFile, release)
            if (apkFile.exists() && !apkFile.delete()) {
                throw IllegalStateException("Could not replace the previous downloaded update.")
            }
            if (!partialFile.renameTo(apkFile)) {
                throw IllegalStateException("Could not finalize the downloaded update file.")
            }

            _updateState.value = UpdateState.ReadyToInstall(apkFile)

            withContext(Dispatchers.Main) {
                launchApkInstaller(apkFile)
            }
        } finally {
            connection.disconnect()
        }
    }

    fun launchApkInstaller(apkFile: File) {
        try {
            if (!apkFile.isFile || apkFile.length() == 0L) {
                _updateState.value = UpdateState.Error("The downloaded APK is missing or incomplete. Download it again.")
                return
            }
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O &&
                !context.packageManager.canRequestPackageInstalls()) {
                awaitingInstallPermission = true
                val permissionIntent = Intent(
                    Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:${context.packageName}")
                ).apply { flags = Intent.FLAG_ACTIVITY_NEW_TASK }
                context.startActivity(permissionIntent)
                // Keep the APK available; the settings screen retries on return.
                _updateState.value = UpdateState.ReadyToInstall(apkFile)
                return
            }

            val apkUri: Uri = FileProvider.getUriForFile(
                context,
                "${context.packageName}.fileprovider",
                apkFile
            )

            val installIntent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(apkUri, "application/vnd.android.package-archive")
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_GRANT_READ_URI_PERMISSION
                clipData = ClipData.newRawUri("Lanyard update", apkUri)
            }

            context.startActivity(installIntent)
            awaitingInstallPermission = false
        } catch (e: Exception) {
            Log.e(tag, "Install launch error", e)
            _updateState.value = UpdateState.Error("Please install downloaded APK from Downloads or Browser: ${e.message}")
        }
    }

    /** Resume the installer after Android returns from per-source install permission settings. */
    fun onHostResumed() {
        if (!awaitingInstallPermission || Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        if (context.packageManager.canRequestPackageInstalls()) {
            awaitingInstallPermission = false
            val apkFile = (_updateState.value as? UpdateState.ReadyToInstall)?.apkFile ?: return
            launchApkInstaller(apkFile)
        }
    }

    private fun validateDownloadedApk(apkFile: File, release: ReleaseInfo) {
        val packageInfo = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            context.packageManager.getPackageArchiveInfo(
                apkFile.absolutePath,
                android.content.pm.PackageManager.PackageInfoFlags.of(0)
            )
        } else {
            @Suppress("DEPRECATION")
            context.packageManager.getPackageArchiveInfo(apkFile.absolutePath, 0)
        } ?: throw IllegalStateException("The downloaded file is not a readable Android APK.")

        if (packageInfo.packageName != context.packageName) {
            throw IllegalStateException("This release APK belongs to a different app and cannot update Lanyard.")
        }
        val apkVersion = packageInfo.versionName?.removeSuffix("-debug")
            ?: throw IllegalStateException("The APK does not contain a version name.")
        if (!apkVersion.equals(release.tagName.removePrefix("v"), ignoreCase = true)) {
            throw IllegalStateException(
                "Release version ${release.tagName} does not match APK version $apkVersion. Please report this release mismatch."
            )
        }
    }
}
