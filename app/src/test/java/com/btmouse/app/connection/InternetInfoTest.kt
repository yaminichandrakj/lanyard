package com.btmouse.app.connection

import com.google.gson.JsonParser
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.UnknownHostException

/** The PC's "internet_info" message; pc_server/remote_tunnel.py phone_info() writes it. */
class InternetInfoTest {
    private val id = "0123456789abcdef0123456789abcdef"
    private val pub = "A".repeat(43) + "="

    private fun parse(json: String) = InternetInfo.parse(JsonParser.parseString(json).asJsonObject)

    @Test
    fun readsTheAddressAndTheLookup() {
        val info = parse(
            """{"type":"internet_info","on":true,"url":"wss://a-b.trycloudflare.com",
               "rv":{"worker":"https://x.workers.dev/","id":"$id","pub":"$pub"}}"""
        )
        assertNotNull(info)
        assertTrue(info!!.on)
        assertEquals("wss://a-b.trycloudflare.com", info.url)
        assertEquals("https://x.workers.dev", info.worker)
        assertTrue(info.hasLookup)
    }

    @Test
    fun otherPacketsAreLeftAlone() {
        assertNull(parse("""{"type":"pong"}"""))
        assertNull(parse("""{"enc":"x","c":"y"}"""))
    }

    @Test
    fun anythingThatIsNotATunnelIsDropped() {
        for (url in listOf("ws://a.trycloudflare.com", "wss://evil.example", "wss://trycloudflare.com.evil.example", "")) {
            assertEquals("", parse("""{"type":"internet_info","url":"$url"}""")!!.url)
        }
        val info = parse("""{"type":"internet_info","on":false,"rv":{"worker":"http://x","id":"$id","pub":"$pub"}}""")!!
        assertFalse(info.on)
        assertFalse(info.hasLookup)
    }

    @Test
    fun failuresSayWhatWentWrong() {
        assertTrue(internetProblemText(530, null).contains("asleep"))
        assertTrue(internetProblemText(403, null).contains("refused"))
        assertTrue(internetProblemText(null, UnknownHostException("x")).contains("can't find"))
    }
}
