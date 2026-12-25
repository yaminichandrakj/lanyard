package com.btmouse.app.data

import com.google.gson.Gson
import com.google.gson.JsonObject

/**
 * Where updates come from. Some mobile networks block GitHub's file servers, so the website that offers Lanyard is asked
 * first. It can be up to an hour behind a new release, so GitHub is asked too when it has nothing new.
 */
object ReleaseFeed {
    val SOURCES = listOf(
        "https://vibilds.vercel.app/updates/lanyard.json",
        "https://api.github.com/repos/yaminichandrakj/lanyard/releases/latest"
    )
    private val FILES = listOf(
        "https://vibilds.vercel.app/files/",
        "https://github.com/yaminichandrakj/lanyard/releases/download/"
    )

    /** The release in one answer, or null when it has no Android app. Both sources answer in GitHub's form. */
    fun parse(json: String): ReleaseInfo? {
        val root = Gson().fromJson(json, JsonObject::class.java)
        val tag = root.get("tag_name")?.asString.orEmpty()
        require(tag.isNotEmpty()) { "The answer names no version" }
        val asset = root.getAsJsonArray("assets")?.map { it.asJsonObject }
            ?.firstOrNull { it.get("name")?.asString.orEmpty().endsWith(".apk", ignoreCase = true) } ?: return null
        val urls = listOf("browser_download_url", "backup_url").mapNotNull { asset.get(it)?.takeIf { v -> v.isJsonPrimitive }?.asString }
            .filter { url -> FILES.any { url.startsWith(it) } }.distinct()
        require(urls.isNotEmpty()) { "The answer points somewhere unexpected" }
        val sha = asset.get("digest")?.takeIf { it.isJsonPrimitive }?.asString
            ?.takeIf { it.startsWith("sha256:", ignoreCase = true) }?.substringAfter(":")
        return ReleaseInfo(
            tagName = tag,
            releaseName = root.get("name")?.takeIf { it.isJsonPrimitive }?.asString ?: tag,
            releaseNotes = root.get("body")?.takeIf { it.isJsonPrimitive }?.asString.orEmpty(),
            downloadUrl = urls.first(),
            apkSize = asset.get("size")?.asLong ?: 0L,
            sha256 = sha,
            backupUrls = urls.drop(1)
        )
    }

    fun isNewer(remoteTag: String, localVersion: String): Boolean {
        val remote = parts(remoteTag)
        val local = parts(localVersion)
        for (i in 0 until maxOf(remote.size, local.size)) {
            val difference = remote.getOrElse(i) { 0 }.compareTo(local.getOrElse(i) { 0 })
            if (difference != 0) return difference > 0
        }
        return false
    }

    private fun parts(version: String) = version.removePrefix("v").trim().split(".").mapNotNull { it.toIntOrNull() }
}
