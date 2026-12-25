package com.btmouse.app.connection

import com.btmouse.app.data.HidConstants
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class HidMouseReportsTest {

    private val left = HidConstants.MOUSE_BUTTON_LEFT

    @Test
    fun smallMoveIsOneReport() {
        val reports = HidMouseReports().move(5, -7, 0, 1, -2)
        assertEquals(1, reports.size)
        assertArrayEquals(byteArrayOf(0, 5, -7, 1, -2), reports[0])
    }

    @Test
    fun fastFlickKeepsItsFullDistance() {
        for ((dx, dy) in listOf(128 to 0, 400 to -300, -127 to 127, -1000 to 3, 2032 to -2032)) {
            val reports = HidMouseReports().move(dx, dy, 0, 0, 0)
            assertEquals(dx, reports.sumOf { it[1].toInt() })
            assertEquals(dy, reports.sumOf { it[2].toInt() })
            assertTrue(reports.all { it[1] >= -127 && it[2] >= -127 })
        }
    }

    @Test
    fun heldButtonStaysDownWhileMoving() {
        val mouse = HidMouseReports()
        mouse.buttons(left)
        assertEquals(left, mouse.move(10, 0, 0, 0, 0)[0][0].toInt())
        mouse.buttons(0)
        assertEquals(0, mouse.move(10, 0, 0, 0, 0)[0][0].toInt())
    }

    @Test
    fun nothingIsHeldAfterReset() {
        val mouse = HidMouseReports()
        mouse.buttons(left)
        mouse.reset()
        assertEquals(0, mouse.move(1, 1, 0, 0, 0)[0][0].toInt())
    }
}
