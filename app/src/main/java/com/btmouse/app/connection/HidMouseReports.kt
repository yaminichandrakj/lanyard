package com.btmouse.app.connection

/**
 * Builds the 5-byte mouse reports the direct Bluetooth link sends: buttons, dx, dy, wheel, pan.
 *
 * Each field holds -127..127, so a fast flick is split into several reports rather than cut
 * short. A button held with the on-screen buttons stays held while the trackpad or air mouse
 * moves the pointer, so dragging works.
 */
class HidMouseReports {

    private var heldButtons = 0

    /** The on-screen buttons (or a tap) changed which buttons are down. */
    @Synchronized
    fun buttons(buttons: Int): ByteArray {
        heldButtons = buttons
        return report(buttons, 0, 0, 0, 0)
    }

    @Synchronized
    fun move(dx: Int, dy: Int, buttons: Int, vScroll: Int, hScroll: Int): List<ByteArray> {
        val down = buttons or heldButtons
        val largest = maxOf(magnitude(dx), magnitude(dy), magnitude(vScroll), magnitude(hScroll))
        val steps = ((largest + MAX - 1) / MAX).coerceIn(1, MAX_STEPS)
        return (1..steps).map { step ->
            report(down, part(dx, step, steps), part(dy, step, steps), part(vScroll, step, steps), part(hScroll, step, steps))
        }
    }

    /** Nothing is held on a link that has just come up or gone away. */
    @Synchronized
    fun reset() {
        heldButtons = 0
    }

    private fun magnitude(value: Int): Int = kotlin.math.abs(value.coerceIn(-LIMIT, LIMIT))

    /** The share of [total] for this step; the shares always add up to the whole movement. */
    private fun part(total: Int, step: Int, steps: Int): Int {
        val t = total.coerceIn(-LIMIT, LIMIT)
        return t * step / steps - t * (step - 1) / steps
    }

    private fun report(buttons: Int, dx: Int, dy: Int, wheel: Int, pan: Int) =
        byteArrayOf(buttons.toByte(), dx.toByte(), dy.toByte(), wheel.toByte(), pan.toByte())

    private companion object {
        const val MAX = 127
        const val MAX_STEPS = 16
        const val LIMIT = MAX * MAX_STEPS
    }
}
