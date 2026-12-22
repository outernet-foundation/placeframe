using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEngine;

namespace Placeframe.Core.Tests
{
    public class MagicLeapVendoredSdkTests
    {
        [Test]
        public void VendoredFolder_HoldsTheSdkPackageJsonAndRuntimeAssembly()
        {
            Assert.That(
                Directory.Exists(VendoredDir),
                Is.True,
                "The vendored Magic Leap SDK folder must exist at packages/unity/Vendor/com.magicleap.unitysdk"
            );

            var packageJsonPath = Path.Combine(VendoredDir, "package.json");
            Assert.That(
                File.Exists(packageJsonPath),
                Is.True,
                "The vendored Magic Leap SDK folder must hold package.json"
            );

            var runtimeAsmdefPath = Path.Combine(VendoredDir, "Runtime", "MagicLeap.SDK.asmdef");
            Assert.That(
                File.Exists(runtimeAsmdefPath),
                Is.True,
                "The vendored copy must hold the SDK Runtime assembly definition, so the harness compiles the vendored copy into the project"
            );

            var runtimeAsmdef = JObject.Parse(File.ReadAllText(runtimeAsmdefPath));
            Assert.That(
                runtimeAsmdef.Value<string>("name"),
                Is.EqualTo("MagicLeap.SDK"),
                "The vendored Runtime assembly definition must keep the SDK assembly name MagicLeap.SDK"
            );
        }

        [Test]
        public void VendoredPackageJson_KeepsTheMagicLeapSdkNameAndVersion260()
        {
            var packageJsonPath = Path.Combine(VendoredDir, "package.json");
            Assert.That(
                File.Exists(packageJsonPath),
                Is.True,
                "The vendored Magic Leap SDK folder must exist at packages/unity/Vendor/com.magicleap.unitysdk and hold package.json"
            );

            var packageJson = JObject.Parse(File.ReadAllText(packageJsonPath));
            Assert.That(
                packageJson.Value<string>("name"),
                Is.EqualTo("org.outernet.magicleap-unitysdk"),
                "The vendored fork must carry the package name org.outernet.magicleap-unitysdk, because Magic Leap owns com.magicleap.unitysdk on npm"
            );
            Assert.That(
                packageJson.Value<string>("version"),
                Is.EqualTo("2.6.0"),
                "The vendored copy must keep the Magic Leap SDK version 2.6.0"
            );
        }

        [Test]
        public void VendoredRenderingFeatureNativeTypes_LeavesNoAmbiguousXrRect2Di()
        {
            Assert.That(
                Directory.Exists(VendoredDir),
                Is.True,
                "The vendored Magic Leap SDK folder must exist at packages/unity/Vendor/com.magicleap.unitysdk"
            );

            var deprecatedPath = Path.Combine(
                VendoredDir,
                "Runtime",
                "Deprecated",
                "OpenXR",
                "MagicLeapRenderingFeatureNativeTypes.cs"
            );
            if (!File.Exists(deprecatedPath))
                return;

            var effectiveText = string.Join(
                "\n",
                EffectiveLines(StripComments(File.ReadAllText(deprecatedPath)), GuardSymbols())
            );

            var nativeTypesUsingActive = HasUsingLine(
                effectiveText,
                "using UnityEngine.XR.OpenXR.NativeTypes;"
            );
            var siblingUsingActive = HasUsingLine(
                effectiveText,
                "using UnityEngine.XR.OpenXR.Features.MagicLeapSupport.MagicLeapOpenXRFeatureNativeTypes;"
            );
            var unqualifiedXrRect2Di = Regex.Matches(effectiveText, @"(?<![\w.])XrRect2Di\b");

            var ambiguous =
                nativeTypesUsingActive && siblingUsingActive && unqualifiedXrRect2Di.Count > 0;
            Assert.That(
                ambiguous,
                Is.False,
                "The vendored Runtime/Deprecated/OpenXR/MagicLeapRenderingFeatureNativeTypes.cs must be guarded, qualified, or deleted, because the npm SDK compiles it unguarded and its unqualified XrRect2Di stays ambiguous between UnityEngine.XR.OpenXR.NativeTypes and MagicLeapOpenXRFeatureNativeTypes under the XR_COMPOSITION_LAYERS define"
            );
        }

        [Test]
        public void HarnessManifest_ReferencesTheVendoredSdkInPlaceOfTheRegistryVersion()
        {
            var manifestPath = Path.Combine(PackagesDir, "manifest.json");
            Assert.That(
                File.Exists(manifestPath),
                Is.True,
                "The harness must hold Packages/manifest.json"
            );
            var manifest = JObject.Parse(File.ReadAllText(manifestPath));

            var reference = (manifest["dependencies"] as JObject)?.Value<string>("org.outernet.magicleap-unitysdk");
            Assert.That(
                reference,
                Is.Not.Null,
                "The harness manifest must declare org.outernet.magicleap-unitysdk"
            );
            Assert.That(
                reference.StartsWith("file:", StringComparison.Ordinal),
                Is.True,
                "The harness manifest must reference org.outernet.magicleap-unitysdk at the vendored folder through a file path, in place of the registry version 2.6.0"
            );

            Assert.That(
                ResolvePackageReference(reference),
                Is.EqualTo(VendoredDir),
                "The harness manifest file reference for org.outernet.magicleap-unitysdk must resolve to packages/unity/Vendor/com.magicleap.unitysdk"
            );
        }

        [Test]
        public void HarnessLock_RecordsTheVendoredSdkAsTheLocalSource()
        {
            var lockPath = Path.Combine(PackagesDir, "packages-lock.json");
            Assert.That(
                File.Exists(lockPath),
                Is.True,
                "The harness must hold Packages/packages-lock.json"
            );
            var packagesLock = JObject.Parse(File.ReadAllText(lockPath));

            var entry = (packagesLock["dependencies"] as JObject)?["org.outernet.magicleap-unitysdk"] as JObject;
            Assert.That(
                entry,
                Is.Not.Null,
                "The harness lock must record org.outernet.magicleap-unitysdk"
            );

            Assert.That(
                entry.Value<string>("source"),
                Is.EqualTo("local"),
                "The harness lock must record the vendored org.outernet.magicleap-unitysdk as a local source, in place of the registry source"
            );

            var recordedPath = entry.Value<string>("version");
            Assert.That(
                string.IsNullOrEmpty(recordedPath),
                Is.False,
                "The harness lock must record the vendored org.outernet.magicleap-unitysdk at its file path"
            );
            Assert.That(
                ResolvePackageReference(recordedPath),
                Is.EqualTo(VendoredDir),
                "The harness lock file path for org.outernet.magicleap-unitysdk must resolve to packages/unity/Vendor/com.magicleap.unitysdk"
            );
        }

        private static string VendoredDir
        {
            get
            {
                var repoRoot = FindRepoRoot();
                Assert.That(
                    repoRoot,
                    Is.Not.Null,
                    "The Unity harness project must sit inside the placeframe git repository"
                );
                return Path.GetFullPath(
                    Path.Combine(repoRoot, "packages", "unity", "Vendor", "com.magicleap.unitysdk")
                );
            }
        }

        private static List<string> EffectiveLines(List<string> lines, HashSet<string> symbols)
        {
            var effective = new List<string>();

            // Track whether an arm matched and whether the current arm is active for each open conditional
            var branches = new Stack<bool[]>();

            foreach (var line in lines)
            {
                var trimmed = line.Trim();
                var isDirective = trimmed.StartsWith("#", StringComparison.Ordinal);
                if (!isDirective && AllBranchesActive(branches))
                    effective.Add(line);
                if (!isDirective)
                    continue;

                var directive = trimmed.Substring(1).Trim();
                var keywordEnd = 0;
                while (
                    keywordEnd < directive.Length
                    && (
                        char.IsLetterOrDigit(directive[keywordEnd])
                        || directive[keywordEnd] == '_'
                    )
                )
                    keywordEnd++;

                var keyword = directive.Substring(0, keywordEnd);
                var rest = directive.Substring(keywordEnd).Trim();

                switch (keyword)
                {
                    case "if":
                    {
                        var active = EvaluateExpression(rest, symbols);
                        branches.Push(new[] { active, active });
                        break;
                    }
                    case "elif":
                    {
                        if (branches.Count == 0)
                            break;
                        var frame = branches.Peek();
                        var active = !frame[0] && EvaluateExpression(rest, symbols);
                        frame[1] = active;
                        frame[0] = frame[0] || active;
                        break;
                    }
                    case "else":
                    {
                        if (branches.Count == 0)
                            break;
                        var frame = branches.Peek();
                        frame[1] = !frame[0];
                        frame[0] = true;
                        break;
                    }
                    case "endif":
                    {
                        if (branches.Count == 0)
                            break;
                        branches.Pop();
                        break;
                    }
                    case "define":
                    {
                        if (!AllBranchesActive(branches) || rest.Length == 0)
                            break;
                        symbols.Add(rest);
                        break;
                    }
                    case "undef":
                    {
                        if (!AllBranchesActive(branches) || rest.Length == 0)
                            break;
                        symbols.Remove(rest);
                        break;
                    }
                }
            }

            return effective;
        }

        private static List<string> StripComments(string text)
        {
            var lines = new List<string>();
            var inBlockComment = false;

            foreach (var line in text.Split(new[] { '\n' }))
            {
                var chars = line.ToCharArray();
                var builder = new StringBuilder();
                var inString = false;

                for (var i = 0; i < chars.Length; i++)
                {
                    var current = chars[i];
                    if (inBlockComment && current == '*' && i + 1 < chars.Length && chars[i + 1] == '/')
                    {
                        inBlockComment = false;
                        builder.Append("  ");
                        i++;
                        continue;
                    }
                    if (inBlockComment)
                    {
                        builder.Append(' ');
                        continue;
                    }
                    if (inString && current == '\\' && i + 1 < chars.Length)
                    {
                        builder.Append(current);
                        builder.Append(chars[i + 1]);
                        i++;
                        continue;
                    }
                    if (inString)
                    {
                        builder.Append(current);
                        inString = current != '"';
                        continue;
                    }
                    if (current == '"')
                    {
                        inString = true;
                        builder.Append(current);
                        continue;
                    }
                    if (current == '/' && i + 1 < chars.Length && chars[i + 1] == '/')
                        break;
                    if (current == '/' && i + 1 < chars.Length && chars[i + 1] == '*')
                    {
                        inBlockComment = true;
                        builder.Append("  ");
                        i++;
                        continue;
                    }
                    builder.Append(current);
                }

                lines.Add(builder.ToString());
            }

            return lines;
        }

        private static HashSet<string> GuardSymbols()
        {
            // Seed XR_COMPOSITION_LAYERS because the XrRect2Di ambiguity appears under that define
            var symbols = new HashSet<string> { "XR_COMPOSITION_LAYERS" };

            var runtimeAsmdefPath = Path.Combine(VendoredDir, "Runtime", "MagicLeap.SDK.asmdef");
            if (!File.Exists(runtimeAsmdefPath))
                return symbols;

            var runtimeAsmdef = JObject.Parse(File.ReadAllText(runtimeAsmdefPath));
            var versionDefines = runtimeAsmdef["versionDefines"] as JArray;
            if (versionDefines == null)
                return symbols;

            foreach (var define in versionDefines)
            {
                if (define.Value<string>("name") != "com.unity.xr.compositionlayers")
                    continue;
                var symbol = define.Value<string>("define");
                if (string.IsNullOrEmpty(symbol))
                    continue;
                symbols.Add(symbol);
            }

            return symbols;
        }

        private static bool HasUsingLine(string effectiveText, string usingLine)
        {
            return effectiveText.Split(new[] { '\n' }).Any(line => line.Trim() == usingLine);
        }

        private static string ResolvePackageReference(string reference)
        {
            var path = reference;
            if (path.StartsWith("file:", StringComparison.Ordinal))
                path = path.Substring("file:".Length);
            if (!Path.IsPathRooted(path))
                path = Path.Combine(PackagesDir, path);
            return Path.GetFullPath(path);
        }

        private static string PackagesDir =>
            Path.GetFullPath(Path.Combine(Application.dataPath, "..", "Packages"));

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

        private static bool AllBranchesActive(Stack<bool[]> branches)
        {
            foreach (var branch in branches)
            {
                if (!branch[1])
                    return false;
            }
            return true;
        }

        private static bool EvaluateExpression(string expression, HashSet<string> symbols)
        {
            try
            {
                var tokens = TokenizeExpression(expression);
                var index = 0;
                var value = ParseOr(tokens, ref index, symbols);
                if (index != tokens.Count)
                    return true;
                return value;
            }
            catch (ArgumentException)
            {
                // Treat an expression the evaluator cannot read as active
                return true;
            }
        }

        private static List<string> TokenizeExpression(string expression)
        {
            var tokens = new List<string>();
            var index = 0;
            while (index < expression.Length)
            {
                var current = expression[index];
                if (char.IsWhiteSpace(current))
                {
                    index++;
                    continue;
                }
                if (char.IsLetterOrDigit(current) || current == '_')
                {
                    var start = index;
                    while (
                        index < expression.Length
                        && (char.IsLetterOrDigit(expression[index]) || expression[index] == '_')
                    )
                        index++;
                    tokens.Add(expression.Substring(start, index - start));
                    continue;
                }
                if (
                    index + 1 < expression.Length
                    && expression[index + 1] == current
                    && (current == '&' || current == '|')
                )
                {
                    tokens.Add(new string(current, 2));
                    index += 2;
                    continue;
                }
                if (current == '!' || current == '(' || current == ')')
                {
                    tokens.Add(current.ToString());
                    index++;
                    continue;
                }
                throw new ArgumentException("The preprocessor expression must contain only supported tokens");
            }
            return tokens;
        }

        private static bool ParseOr(List<string> tokens, ref int index, HashSet<string> symbols)
        {
            var value = ParseAnd(tokens, ref index, symbols);
            while (index < tokens.Count && tokens[index] == "||")
            {
                index++;
                value = ParseAnd(tokens, ref index, symbols) || value;
            }
            return value;
        }

        private static bool ParseAnd(List<string> tokens, ref int index, HashSet<string> symbols)
        {
            var value = ParseUnary(tokens, ref index, symbols);
            while (index < tokens.Count && tokens[index] == "&&")
            {
                index++;
                value = ParseUnary(tokens, ref index, symbols) && value;
            }
            return value;
        }

        private static bool ParseUnary(List<string> tokens, ref int index, HashSet<string> symbols)
        {
            if (index >= tokens.Count)
                throw new ArgumentException("The preprocessor expression must not end where an operand is expected");

            var token = tokens[index];
            index++;

            if (token == "!")
                return !ParseUnary(tokens, ref index, symbols);
            if (token == "true")
                return true;
            if (token == "false")
                return false;
            if (token != "(")
                return symbols.Contains(token);

            var value = ParseOr(tokens, ref index, symbols);
            if (index >= tokens.Count || tokens[index] != ")")
                throw new ArgumentException("The preprocessor expression must close every parenthesis it opens");
            index++;
            return value;
        }
    }
}
