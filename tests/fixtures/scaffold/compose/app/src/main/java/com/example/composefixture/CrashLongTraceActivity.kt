package com.example.composefixture

import android.app.Activity
import android.os.Bundle

/**
 * Throws from `onCreate` with a stack trace longer than one log record holds.
 *
 * The runtime logs an uncaught exception into the crash buffer through
 * `Log.printlns`, which cuts what it prints into records of at most one
 * logger payload, at line breaks. CrashOnLaunchActivity's trace fits in one
 * record; this one does not: a recursion [DEPTH] calls deep, under two
 * wrapping causes. Recorded as `launch_crash_long_trace_records`, so how a
 * crash spread over several records reads is taken from the device, not
 * assumed.
 *
 *     adb -s emulator-5554 shell am start -W -n \
 *       com.example.composefixture/.CrashLongTraceActivity
 */
class CrashLongTraceActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        try {
            descend(DEPTH)
        } catch (cause: IllegalStateException) {
            throw RuntimeException(
                "CrashLongTraceActivity throws in onCreate on purpose",
                IllegalArgumentException("the middle cause", cause),
            )
        }
    }

    private fun descend(left: Int): Int {
        if (left == 0) {
            throw IllegalStateException("the deepest cause, $DEPTH calls down")
        }
        return descend(left - 1) + 1
    }

    private companion object {
        const val DEPTH = 120
    }
}
