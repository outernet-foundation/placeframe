using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEngine;

namespace Placeframe.Core.Tests
{
    public class AndroidXRPackageTests
    {
        [Test]
        public void PackageFolder_HoldsManifestAsmdefAndProviderSource()
        {
            Assert.That(
                Directory.Exists(PackageDir),
                Is.True,
                "The org.outernet.placeframe.androidxr package folder must exist at Assets/Package/AndroidXR"
            );
            Assert.That(
                File.Exists(Path.Combine(PackageDir, "package.json")),
                Is.True,
                "The AndroidXR package folder must hold package.json"
            );
            Assert.That(
                File.Exists(Path.Combine(PackageDir, "Runtime", "Plerion.VPS.AndroidXR.asmdef")),
                Is.True,
                "The AndroidXR package folder must hold Runtime/Plerion.VPS.AndroidXR.asmdef"
            );
            Assert.That(
                File.Exists(Path.Combine(PackageDir, "Runtime", "AndroidXRCameraProvider.cs")),
                Is.True,
                "The AndroidXR package folder must hold Runtime/AndroidXRCameraProvider.cs"
            );
        }

        [Test]
        public void PackageFolder_CommitsUnityMetaFilesForEveryFileAndFolder()
        {
            Assert.That(
                Directory.Exists(PackageDir),
                Is.True,
                "The org.outernet.placeframe.androidxr package folder must exist at Assets/Package/AndroidXR"
            );

            var tracked = GitTrackedFiles(PackageDir, PackageDir + ".meta");
            var missingMetas = new List<string>();
            var untrackedFiles = new List<string>();

            CheckCommitted(PackageDir + ".meta", tracked, missingMetas, untrackedFiles);
            CheckTreeCommitted(PackageDir, tracked, missingMetas, untrackedFiles);

            Assert.That(
                missingMetas,
                Is.Empty,
                "Unity .meta files must exist for every file and folder in the AndroidXR package"
            );
            Assert.That(
                untrackedFiles,
                Is.Empty,
                "Every file in the AndroidXR package, including each .meta file, must be committed to git"
            );
        }

        [Test]
        public void PackageJson_NamesThePackageOrgOuternetPlaceframeAndroidXR()
        {
            var manifest = LoadManifest();

            Assert.That(
                manifest.Value<string>("name"),
                Is.EqualTo("org.outernet.placeframe.androidxr"),
                "The package name must be org.outernet.placeframe.androidxr"
            );
        }

        [Test]
        public void PackageJson_DeclaresOnlyPlaceframeUnitaskAndR3()
        {
            var manifest = LoadManifest();
            var dependencyKeys = (manifest["dependencies"] as JObject)?
                .Properties()
                .Select(property => property.Name)
                .ToList() ?? new List<string>();

            Assert.That(
                dependencyKeys,
                Does.Contain("org.outernet.placeframe"),
                "package.json must declare org.outernet.placeframe"
            );
            Assert.That(
                dependencyKeys,
                Does.Contain("com.cysharp.unitask"),
                "package.json must declare UniTask"
            );
            Assert.That(
                dependencyKeys.Contains("com.cysharp.r3") || dependencyKeys.Contains("org.nuget.r3"),
                Is.True,
                "package.json must declare R3"
            );

            var allowed = new HashSet<string>
            {
                "org.outernet.placeframe",
                "com.cysharp.unitask",
                "com.cysharp.r3",
                "org.nuget.r3"
            };
            var unexpected = dependencyKeys.Where(key => !allowed.Contains(key)).ToList();

            Assert.That(
                unexpected,
                Is.Empty,
                "package.json declares only org.outernet.placeframe, UniTask, and R3"
            );
        }

        private static JObject LoadManifest()
        {
            var manifestPath = Path.Combine(PackageDir, "package.json");
            Assert.That(
                File.Exists(manifestPath),
                Is.True,
                "The AndroidXR package folder must hold package.json"
            );
            return JObject.Parse(File.ReadAllText(manifestPath));
        }

        private static string PackageDir => Path.Combine(Application.dataPath, "Package", "AndroidXR");

        private static HashSet<string> GitTrackedFiles(params string[] paths)
        {
            var repoRoot = FindRepoRoot();
            Assert.That(
                repoRoot,
                Is.Not.Null,
                "The Unity harness project must sit inside the placeframe git repository"
            );

            var arguments = new StringBuilder("ls-files --");
            foreach (var path in paths)
                arguments.Append(" \"").Append(path).Append('"');

            var startInfo = new ProcessStartInfo
            {
                FileName = "git",
                Arguments = arguments.ToString(),
                WorkingDirectory = repoRoot,
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true
            };

            using (var process = Process.Start(startInfo))
            {
                var stdout = process.StandardOutput.ReadToEnd();
                var stderr = process.StandardError.ReadToEnd();
                Assert.That(process.WaitForExit(10000), Is.True, "git ls-files timed out");
                Assert.That(process.ExitCode, Is.EqualTo(0), "git ls-files failed: " + stderr);

                var tracked = new HashSet<string>();
                foreach (
                    var line in stdout.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries)
                )
                    tracked.Add(Path.GetFullPath(Path.Combine(repoRoot, line)));
                return tracked;
            }
        }

        private static string FindRepoRoot()
        {
            for (
                var directory = new DirectoryInfo(Application.dataPath);
                directory != null;
                directory = directory.Parent
            )
            {
                if (!Directory.Exists(Path.Combine(directory.FullName, ".git")))
                    continue;
                return directory.FullName;
            }
            return null;
        }

        private static void CheckTreeCommitted(
            string directory,
            HashSet<string> tracked,
            List<string> missingMetas,
            List<string> untrackedFiles
        )
        {
            CheckCommitted(directory + ".meta", tracked, missingMetas, untrackedFiles);

            foreach (var file in Directory.GetFiles(directory))
            {
                CheckCommitted(file, tracked, missingMetas, untrackedFiles);
                if (!file.EndsWith(".meta", StringComparison.OrdinalIgnoreCase))
                    CheckCommitted(file + ".meta", tracked, missingMetas, untrackedFiles);
            }

            foreach (var subdirectory in Directory.GetDirectories(directory))
                CheckTreeCommitted(subdirectory, tracked, missingMetas, untrackedFiles);
        }

        private static void CheckCommitted(
            string path,
            HashSet<string> tracked,
            List<string> missingMetas,
            List<string> untrackedFiles
        )
        {
            if (!File.Exists(path))
            {
                missingMetas.Add(path);
                return;
            }

            if (!tracked.Contains(path))
                untrackedFiles.Add(path);
        }

    }
}
