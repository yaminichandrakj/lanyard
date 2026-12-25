package com.btmouse.app.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

class ReleaseFeedTest {
    private val site = "https://vibilds.vercel.app/files/0123456789ab/Lanyard-v1.9.12.apk"
    private val git = "https://github.com/yaminichandrakj/lanyard/releases/download/v1.9.12/Lanyard-v1.9.12.apk"
    private fun answer(url: String, backup: String? = null, name: String = "Lanyard-v1.9.12.apk") =
        """{"tag_name":"v1.9.12","name":null,"body":"- One thing","assets":[{"name":"Lanyard-Companion.exe","browser_download_url":"$git"},{"name":"$name","size":5,"digest":"sha256:ab","browser_download_url":"$url"${if (backup == null) "" else ",\"backup_url\":\"$backup\""}}]}"""

    @Test fun theWebsiteIsAskedAndUsedFirst() {
        assertTrue(ReleaseFeed.SOURCES.first().startsWith("https://vibilds.vercel.app/"))
        val r = ReleaseFeed.parse(answer(site, git))!!
        assertEquals(site, r.downloadUrl); assertEquals(listOf(git), r.backupUrls)
        assertEquals("ab", r.sha256); assertEquals("v1.9.12", r.releaseName); assertEquals(5L, r.apkSize)
    }

    @Test fun githubsOwnAnswerStillWorks() {
        val r = ReleaseFeed.parse(answer(git))!!
        assertEquals(git, r.downloadUrl); assertTrue(r.backupUrls.isEmpty())
    }

    @Test fun otherAddressesAreNeverFollowed() {
        assertThrows(IllegalArgumentException::class.java) { ReleaseFeed.parse(answer("https://example.com/a.apk")) }
        assertTrue(ReleaseFeed.parse(answer(site, "https://example.com/a.apk"))!!.backupUrls.isEmpty())
        assertThrows(Exception::class.java) { ReleaseFeed.parse("<html>") }
        assertNull(ReleaseFeed.parse(answer(git, name = "notes.txt")))
    }

    @Test fun versionsAreComparedAsNumbers() {
        assertTrue(ReleaseFeed.isNewer("v1.9.12", "1.9.9")); assertTrue(ReleaseFeed.isNewer("v2.0", "1.9.12"))
        assertFalse(ReleaseFeed.isNewer("v1.9.12", "1.9.12")); assertFalse(ReleaseFeed.isNewer("v1.9.11", "1.9.12"))
    }
}
