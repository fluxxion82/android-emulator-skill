package com.example.composefixture

import android.app.Activity
import android.os.Bundle

/**
 * Throws from `onCreate`, so the app dies while it is being launched.
 *
 * `build_and_test --run` launches the app and watches it for a crash. What
 * `am start -W` reports when the activity throws before the wait completes,
 * and which records the crash leaves in the log, are recorded from this
 * activity rather than guessed: `launch_crash_on_launch_*`,
 * `launch_crash_before_pidof_*` and `launch_crash_loop_records`.
 *
 * A real exception thrown by the app's own code, unlike `am crash`, which
 * asks ActivityManager to crash a running process from outside it. Like
 * StrictModeActivity, it is its own activity so DefaultActivity's recorded
 * screens cannot drift.
 *
 *     adb -s emulator-5554 shell am start -W -n \
 *       com.example.composefixture/.CrashOnLaunchActivity
 */
class CrashOnLaunchActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        throw IllegalStateException("CrashOnLaunchActivity throws in onCreate on purpose")
    }
}
