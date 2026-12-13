package org.outernet.placeframe.androidxr;

import android.graphics.ImageFormat;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.media.ExifInterface;
import android.media.Image;
import android.media.ImageReader;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.util.Log;
import android.view.Surface;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.util.Arrays;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.atomic.AtomicReference;

// Own the Camera2 callbacks because C# cannot subclass them
public final class AndroidXRCamera2Capture implements AutoCloseable
{
    private static final int MaxImages = 2;

    private static final String LogTag = "PlaceframeAndroidXRCamera";

    // The Unity JNI bridge must poll from the main thread, so this object must never block the caller
    private static final long SessionTimeoutMillis = 10000;

    private final CameraManager cameraManager;
    private final String cameraId;
    private final int width;
    private final int height;

    private final CountDownLatch sessionReady = new CountDownLatch(1);
    private final AtomicReference<String> failure = new AtomicReference<String>();

    private volatile byte[] stillBytes;

    private boolean exifOrientationLogged;
    private long startedAtMillis;

    private HandlerThread captureThread;
    private Handler captureHandler;
    private ImageReader imageReader;
    private CameraDevice cameraDevice;
    private CameraCaptureSession captureSession;

    public AndroidXRCamera2Capture(CameraManager cameraManager, String cameraId, int width, int height)
    {
        this.cameraManager = cameraManager;
        this.cameraId = cameraId;
        this.width = width;
        this.height = height;
    }

    public void start() throws CameraAccessException
    {
        if (captureSession != null)
        {
            return;
        }

        startedAtMillis = SystemClock.elapsedRealtime();
        captureThread = new HandlerThread("PlaceframeAndroidXRCamera");
        captureThread.start();
        captureHandler = new Handler(captureThread.getLooper());

        // Keep the stills camera-encoded because the out-of-band intrinsics apply to the delivered image unmodified
        imageReader = ImageReader.newInstance(width, height, ImageFormat.JPEG, MaxImages);
        imageReader.setOnImageAvailableListener(new ImageReader.OnImageAvailableListener()
        {
            @Override
            public void onImageAvailable(ImageReader reader)
            {
                Image image = null;
                try
                {
                    image = reader.acquireLatestImage();
                    if (image == null)
                    {
                        return;
                    }

                    ByteBuffer buffer = image.getPlanes()[0].getBuffer();
                    byte[] bytes = new byte[buffer.remaining()];
                    buffer.get(bytes);
                    stillBytes = bytes;
                }
                finally
                {
                    if (image != null)
                    {
                        image.close();
                    }
                }
            }
        }, captureHandler);

        cameraManager.openCamera(cameraId, new CameraDevice.StateCallback()
        {
            @Override
            public void onOpened(CameraDevice camera)
            {
                cameraDevice = camera;
                try
                {
                    Surface surface = imageReader.getSurface();
                    cameraDevice.createCaptureSession(
                            Arrays.asList(surface),
                            new CameraCaptureSession.StateCallback()
                            {
                                @Override
                                public void onConfigured(CameraCaptureSession session)
                                {
                                    captureSession = session;
                                    sessionReady.countDown();
                                    try
                                    {
                                        requestStill();
                                    }
                                    catch (CameraAccessException e)
                                    {
                                        fail("First capture request failed: " + e.getMessage());
                                    }
                                }

                                @Override
                                public void onConfigureFailed(CameraCaptureSession session)
                                {
                                    fail("Capture session configuration failed");
                                }
                            },
                            captureHandler);
                }
                catch (CameraAccessException e)
                {
                    fail("Capture session creation failed: " + e.getMessage());
                }
            }

            @Override
            public void onDisconnected(CameraDevice camera)
            {
                fail("Camera disconnected");
                close();
            }

            @Override
            public void onError(CameraDevice camera, int error)
            {
                fail("Camera error " + error);
                close();
            }
        }, captureHandler);
    }

    // Take the latest JPEG still if one arrived and keep the next capture in flight; never blocks the caller
    public byte[] tryTakeStill() throws CameraAccessException
    {
        String failureMessage = failure.get();
        if (failureMessage != null)
        {
            throw new IllegalStateException(failureMessage);
        }

        if (sessionReady.getCount() > 0)
        {
            if (SystemClock.elapsedRealtime() - startedAtMillis > SessionTimeoutMillis)
            {
                failureMessage = failure.get();
                throw new IllegalStateException(
                        failureMessage != null ? failureMessage : "Camera session was not configured in time");
            }

            return null;
        }

        byte[] bytes = stillBytes;
        stillBytes = null;
        if (bytes == null || bytes.length == 0)
        {
            // A capture is already in flight
            return null;
        }

        requestStill();
        logExifOrientationOnce(bytes);

        return bytes;
    }

    private void requestStill() throws CameraAccessException
    {
        if (cameraDevice == null || captureSession == null)
        {
            return;
        }

        CaptureRequest.Builder request = cameraDevice.createCaptureRequest(
                CameraDevice.TEMPLATE_STILL_CAPTURE);
        request.addTarget(imageReader.getSurface());
        captureSession.capture(request.build(), new CameraCaptureSession.CaptureCallback()
        {
        }, captureHandler);
    }

    // The out-of-band intrinsics config must report the rotation the delivered JPEG carries, so log it for the first still
    private void logExifOrientationOnce(byte[] bytes)
    {
        if (exifOrientationLogged)
        {
            return;
        }
        exifOrientationLogged = true;

        try
        {
            ExifInterface exif = new ExifInterface(new ByteArrayInputStream(bytes));
            Log.i(LogTag, "First JPEG still EXIF orientation: " + exif.getAttributeInt(ExifInterface.TAG_ORIENTATION, -1));
        }
        catch (IOException exception)
        {
            Log.w(LogTag, "The first JPEG still carries no readable EXIF orientation", exception);
        }
    }

    @Override
    public synchronized void close()
    {
        failure.compareAndSet(null, "The capture is closed");
        sessionReady.countDown();

        if (captureSession != null)
        {
            captureSession.close();
            captureSession = null;
        }

        if (cameraDevice != null)
        {
            cameraDevice.close();
            cameraDevice = null;
        }

        if (imageReader != null)
        {
            imageReader.close();
            imageReader = null;
        }

        if (captureThread != null)
        {
            captureThread.quitSafely();
            try
            {
                captureThread.join(1000);
            }
            catch (InterruptedException e)
            {
                Thread.currentThread().interrupt();
            }
            captureThread = null;
        }

        captureHandler = null;
    }

    private void fail(String message)
    {
        failure.compareAndSet(null, message);
        sessionReady.countDown();
    }
}
