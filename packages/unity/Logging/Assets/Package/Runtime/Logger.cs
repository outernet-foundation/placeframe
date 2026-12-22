using System;
using System.Collections.Generic;
using System.Net.Http;
using System.Threading.Tasks;
using Cysharp.Threading.Tasks;
using R3;
using Serilog;
using UnityEngine;

namespace Outernet.Logging
{
    public static class Logger<TLogGroup> where TLogGroup : struct, Enum
    {
        public static Serilog.Core.Logger logger { get; private set; }
        public static ILogHandler defaultUnityLogHandler;
        [ThreadStatic] internal static bool emittingToUnity;

        private static string _deviceName;
        public static string DeviceName => _deviceName;

        private static IDisposable subscriptions;
        private static IReadOnlyList<string> benignErrorSubstrings = Array.Empty<string>();
        private static LokiSink _lokiSink;

        public static void Initialize(IEnumerable<(string key, string value)> labels, IEnumerable<string> suppressErrors = null)
        {
            benignErrorSubstrings = suppressErrors != null ? new List<string>(suppressErrors) : Array.Empty<string>();
            _deviceName = SystemInfo.deviceName;

            _lokiSink = new LokiSink(labels);

            logger = new LoggerConfiguration()
                .MinimumLevel.Verbose()
                .Enrich.With<Enricher<TLogGroup>>()
                .WriteTo.Unity<TLogGroup>()
                .WriteTo.Sink(_lokiSink)
                .CreateLogger();

            defaultUnityLogHandler = Debug.unityLogger.logHandler;
            Debug.unityLogger.logHandler = new SerilogLogHandler();

            global::Serilog.Debugging.SelfLog.Enable(
                error =>
                {
                    // Guard against the SelfLog → defaultUnityLogHandler → Application.logMessageReceivedThreaded
                    // → UnityLogMessageReceived → Serilog → LokiSink.Emit feedback loop. Without this,
                    // a sustained sink fault (LokiSink emits via SelfLog on every drain failure) keeps
                    // re-queuing its own error message and the queue grows unboundedly.
                    emittingToUnity = true;
                    try
                    {
                        defaultUnityLogHandler.LogFormat(LogType.Error, null, error);
                    }
                    finally
                    {
                        emittingToUnity = false;
                    }
                });

            Application.SetStackTraceLogType(LogType.Log, StackTraceLogType.None);
            Application.SetStackTraceLogType(LogType.Warning, StackTraceLogType.None);
            Application.SetStackTraceLogType(LogType.Error, StackTraceLogType.None);
            Application.SetStackTraceLogType(LogType.Exception, StackTraceLogType.None);
            Application.SetStackTraceLogType(LogType.Assert, StackTraceLogType.None);

            subscriptions = Disposable.Combine(
                // logMessageReceivedThreaded: Unity fires logMessageReceived only for
                // main-thread messages, so worker-thread engine logs (shader compiler
                // errors) would never reach the Serilog pipeline.
                Observable
                    .FromEvent<Application.LogCallback, (string condition, string stackTrace, LogType type)>(
                        handler => (condition, stackTrace, type) => handler((condition, stackTrace, type)),
                        handler => Application.logMessageReceivedThreaded += handler,
                        handler => Application.logMessageReceivedThreaded -= handler)
                    .Subscribe(tuple => UnityLogMessageReceived(tuple.condition, tuple.stackTrace, tuple.type)),

                Observable
                    .FromEvent<Exception>(
                        handler => UniTaskScheduler.UnobservedTaskException += handler,
                        handler => UniTaskScheduler.UnobservedTaskException -= handler)
                    .Subscribe(exception => Log<TLogGroup>.Error(exception, "UniTaskScheduler UnobservedTaskException")),

                Observable
                    .FromEventHandler<UnobservedTaskExceptionEventArgs>(
                        handler => TaskScheduler.UnobservedTaskException += handler,
                        handler => TaskScheduler.UnobservedTaskException -= handler)
                    .Subscribe(args => Log<TLogGroup>.Error(args.e.Exception, "TaskScheduler UnobservedTaskException: sender {0}", args.sender))
            );

            ObservableSystem.RegisterUnhandledExceptionHandler(exception => Log<TLogGroup>.Error(exception, "R3 subscription unhandled exception"));
        }

        public static void EnableLoki(string apiUrl, HttpMessageHandler authHandler)
        {
            _lokiSink.Enable(apiUrl, authHandler);
        }

        public static void Terminate()
        {
            _lokiSink?.Dispose();
            _lokiSink = null;
            subscriptions.Dispose();
            logger.Dispose();
        }

        public static void Serilog(LogLevel level, TLogGroup group, Exception exception, string messageTemplate, params object[] propertyValues)
        {
            messageTemplate ??= string.Empty;

            if (messageTemplate == string.Empty && exception != null)
            {
                messageTemplate = exception.Message;
            }

            var loggerWithContext = logger.ForContext("logGroup", group.ToString());

            switch (level)
            {
                case LogLevel.Trace:
                    loggerWithContext.Verbose(exception, messageTemplate, propertyValues);
                    break;
                case LogLevel.Debug:
                    loggerWithContext.Debug(exception, messageTemplate, propertyValues);
                    break;
                case LogLevel.Info:
                    loggerWithContext.Information(exception, messageTemplate, propertyValues);
                    break;
                case LogLevel.Warn:
                    loggerWithContext.Warning(exception, messageTemplate, propertyValues);
                    break;
                case LogLevel.Error:
                    loggerWithContext.Error(exception, messageTemplate, propertyValues);
                    break;
                case LogLevel.Fatal:
                    loggerWithContext.Fatal(exception, messageTemplate, propertyValues);
                    break;
            }
        }

        static LogType SuppressBenignErrors(LogType type, string message)
        {
            if ((type == LogType.Exception || type == LogType.Error) && benignErrorSubstrings.Count > 0)
            {
                for (int i = 0; i < benignErrorSubstrings.Count; i++)
                {
                    if (message.Contains(benignErrorSubstrings[i]))
                        return LogType.Log;
                }
            }
            return type;
        }

        [InnerFramesHiddenFromStackTrace]
        static void UnityLogMessageReceived(string condition, string _, LogType type)
        {
            if (emittingToUnity) return;

            type = SuppressBenignErrors(type, condition);

            switch (type)
            {
                case LogType.Assert:
                    Log<TLogGroup>.Fatal(condition);
                    break;
                case LogType.Error:
                    Log<TLogGroup>.Error(condition);
                    break;
                case LogType.Warning:
                case LogType.Log:
                    Log<TLogGroup>.Warn(condition);
                    break;
            }
        }

        class SerilogLogHandler : ILogHandler
        {
            [InnerFramesHiddenFromStackTrace]
            public void LogFormat(LogType logType, UnityEngine.Object context, string format, params object[] args)
            {
                string message = string.Format(format, args);
                logType = SuppressBenignErrors(logType, message);

                switch (logType)
                {
                    case LogType.Assert:
                        Log<TLogGroup>.Fatal(message);
                        break;
                    case LogType.Error:
                        Log<TLogGroup>.Error(message);
                        break;
                    case LogType.Warning:
                        Log<TLogGroup>.Warn(message);
                        break;
                    case LogType.Log:
                        Log<TLogGroup>.Info(message);
                        break;
                }
            }

            [InnerFramesHiddenFromStackTrace]
            public void LogException(Exception exception, UnityEngine.Object context)
            {
                Log<TLogGroup>.Error(exception, "Unity exception");
            }
        }
    }
}
