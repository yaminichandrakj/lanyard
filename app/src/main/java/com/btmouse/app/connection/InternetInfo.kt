package com.btmouse.app.connection

import com.google.gson.JsonObject
import java.net.ConnectException
import java.net.SocketTimeoutException
import java.net.URI
import java.net.UnknownHostException
import javax.net.ssl.SSLException

/**
 * The PC's "internet_info" message: whether its Internet access is on, its current tunnel
 * address, and where to look up the next one. Only trusted when it arrived sealed.
 */
data class InternetInfo(
    val on: Boolean,
    val url: String,
    val worker: String,
    val id: String,
    val pub: String
) {
    val hasLookup: Boolean get() = worker.isNotEmpty()

    companion object {
        const val TYPE = "internet_info"

        /** Null when [packet] isn't this message. Parts that don't look right come back empty. */
        fun parse(packet: JsonObject): InternetInfo? {
            if (text(packet, "type") != TYPE) return null
            val rv = packet.get("rv")?.takeIf { it.isJsonObject }?.asJsonObject
            val worker = text(rv, "worker").trimEnd('/')
            val id = text(rv, "id")
            val pub = text(rv, "pub")
            val lookupOk = worker.startsWith("https://") && id.matches(Regex("[a-f0-9]{16,64}")) && pub.length == 44
            return InternetInfo(
                on = packet.get("on")?.takeIf { it.isJsonPrimitive }?.asBoolean ?: true,
                url = text(packet, "url").takeIf { isTunnelUrl(it) }.orEmpty(),
                worker = if (lookupOk) worker else "",
                id = if (lookupOk) id else "",
                pub = if (lookupOk) pub else ""
            )
        }

        fun isTunnelUrl(url: String): Boolean = runCatching {
            val uri = URI(url)
            uri.scheme == "wss" && uri.host.orEmpty().endsWith(".trycloudflare.com")
        }.getOrDefault(false)

        private fun text(obj: JsonObject?, key: String): String =
            obj?.get(key)?.takeIf { it.isJsonPrimitive }?.asString?.trim().orEmpty()
    }
}

/** Why the internet link didn't come up, in words that say what to do about it. */
internal fun internetProblemText(httpCode: Int?, error: Throwable?): String = when {
    httpCode != null && httpCode >= 500 ->
        "the PC isn't answering at its address. It may be asleep or just restarted. Trying again."
    httpCode != null && httpCode >= 400 ->
        "this network refused the connection (HTTP $httpCode). Try mobile data or another Wi-Fi."
    error is UnknownHostException ->
        "this network can't find the PC's address yet. A new address takes a minute or two; " +
            "if it stays like this, the network may block it. Try another one."
    error is SSLException ->
        "this network is interfering with secure connections. Sign in to it, or try another one."
    error is SocketTimeoutException || error is ConnectException ->
        "no answer. Check that this phone has internet."
    else -> "the connection dropped. Trying again."
}
