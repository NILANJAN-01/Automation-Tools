package com.example.cardemo;

import android.app.Service;
import android.os.RemoteException;
import android.util.Log;
import android.util.Slog;

public class CarDemoService extends Service {
    private static final String TAG = "CarDemoService";
    private int mVersion;

    @Override
    public void onCreate() {
        super.onCreate();
        Log.i(TAG, "onCreate: connecting to vehicle HAL");
        try {
            connectHal();
            Log.i(TAG, "Vehicle HAL connected, version " + mVersion);
        } catch (RemoteException e) {
            Log.e(TAG, "Failed to connect to vehicle HAL", e);
        }
        Log.i(TAG, "CarDemoService ready");
    }

    private void onSpeedChanged(float speed) {
        Log.d(TAG, "speed=" + speed);
        if (speed < 0) {
            // A comment with "quotes" and { braces } must not confuse the scanner.
            Log.w(TAG, String.format("Invalid speed %.1f from property %d", speed,
                    VehicleProperty.PERF_VEHICLE_SPEED));
        }
    }

    void retry(int attempt) {
        Slog.w(TAG, "Retrying HAL call, attempt " + attempt);
    }

    private void connectHal() throws RemoteException {
        Runnable r = new Runnable() {
            @Override
            public void run() {
                Log.v(TAG, "worker started");
            }
        };
    }
}
