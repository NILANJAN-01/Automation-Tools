package com.example.cardemo

import android.util.Log
import java.io.IOException

class TripRecorder {
    companion object {
        private const val TAG = "TripRecorder"
    }

    fun start(tripId: Long) {
        Log.i(TAG, "Trip $tripId started")
    }

    fun save(path: String) {
        try {
            write(path)
        } catch (e: IOException) {
            Log.w(TAG, "Could not save trip to ${path}: ${e.message}")
        }
    }

    private fun write(path: String) {}
}
