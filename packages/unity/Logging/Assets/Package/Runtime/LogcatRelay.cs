#if !UNITY_EDITOR && UNITY_ANDROID
using System;
using UnityEngine;

namespace Outernet.Logging
{
    public static class LogcatRelay
    {
        public delegate void ForwardLine(string level, string tag, int pid, string message);

        static AndroidJavaClass readerClass;
        static LineListenerProxy proxy;

        public static void Start(string[] tagFilters, ForwardLine forward)
        {
            if (proxy != null || forward == null)
                return;

            try
            {
                readerClass = new AndroidJavaClass("io.outernet.logging.LogcatReader");
                proxy = new LineListenerProxy(forward);
                readerClass.CallStatic("start", proxy, tagFilters);
            }
            catch (Exception exception)
            {
                Debug.LogException(exception);
                readerClass?.Dispose();
                readerClass = null;
                proxy = null;
            }
        }

        public static void Stop()
        {
            if (readerClass == null)
                return;

            try
            {
                readerClass.CallStatic("stop");
            }
            catch (Exception exception)
            {
                Debug.LogException(exception);
            }

            readerClass.Dispose();
            readerClass = null;
            proxy = null;
        }

        // AndroidJavaProxy dispatches onLine on the Java reader thread; the
        // consumer's ForwardLine must be thread-safe (Serilog and the Loki sink are).
        sealed class LineListenerProxy : AndroidJavaProxy
        {
            readonly ForwardLine forward;

            public LineListenerProxy(ForwardLine forward) : base("io.outernet.logging.LogcatReader$LineListener")
            {
                this.forward = forward;
            }

            public void onLine(string level, string tag, int pid, string message)
            {
                // The Unity console sink re-prints every managed line under the Unity tag
                // with its managed stack; drop the prelude line and the Method(Args) and
                // truncated stack-fragment lines so console output does not feed the relay.
                // The console sink is suppressed while forwarding, so a relayed line cannot
                // re-print itself back into logcat — otherwise the relay loops on its own
                // output and floods both logcat and the queue.
                int paren = message.IndexOf('(');
                bool methodSignature = paren > 0 && char.IsLetter(message[0]) && message.LastIndexOf(' ', paren) < 0;
                bool truncatedFragment = message.IndexOf(' ') < 0 && message.IndexOf('.') >= 0 && char.IsLetter(message[0]);
                bool consoleReprint = message.StartsWith("[") || message.StartsWith("<color=") || methodSignature || truncatedFragment;
                if (tag == "Unity" && consoleReprint)
                    return;

                ConsoleSinkSuppression.active = true;
                try
                {
                    forward(level, tag, pid, message);
                }
                finally
                {
                    ConsoleSinkSuppression.active = false;
                }
            }
        }
    }
}
#endif
