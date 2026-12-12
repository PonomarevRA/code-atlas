using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using System.Text.Json;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;

/// <summary>Index captured C# texts in memory. No subject project, analyzer or generator is loaded.</summary>
internal static class BulkWorker
{
    private const int MiB = 1024 * 1024;
    private const int MaxFiles = 256;
    private const int MaxBytes = 32 * MiB;
    private static readonly JsonSerializerOptions JsonOptions = new() { PropertyNamingPolicy = JsonNamingPolicy.CamelCase };

    /// <summary>Preserve request order even when target frameworks share a single worker process.</summary>
    internal static int Run()
    {
        using var request = JsonDocument.Parse(Worker.ReadInput(MaxBytes), new JsonDocumentOptions { MaxDepth = 8 });
        var input = request.RootElement;
        var files = input.GetProperty("files");
        if (files.GetArrayLength() is < 1 or > MaxFiles) throw new ArgumentException("file-budget");
        bool bind = !input.TryGetProperty("bind", out var option) || option.GetBoolean();
        var results = new object[files.GetArrayLength()];
        var groups = new Dictionary<(string, LanguageVersion), List<BulkSyntax>>();
        var seen = new HashSet<(string, string)>();
        int index = 0, bytes = 0, facts = 0;
        foreach (var file in files.EnumerateArray())
        {
            string path = file.GetProperty("path").GetString() ?? "";
            string cohort = file.TryGetProperty("cohort", out var key) ? key.GetString() ?? "" : "";
            if (path.Length > 2048 || path.Contains('\0') || !Worker.SafeRelativePath(path)
                || !path.EndsWith(".cs", StringComparison.OrdinalIgnoreCase)
                || cohort.Length > 4096 || !seen.Add((cohort, path)))
                throw new ArgumentException("invalid-source-identity");

            string text = file.GetProperty("text").GetString() ?? throw new ArgumentException("missing-text");
            int size = Encoding.UTF8.GetByteCount(text);
            bytes += size;
            if (bytes > 8 * MiB) throw new ArgumentException("source-budget");
            try
            {
                if (size > 2 * MiB) throw new InvalidDataException("file-budget");
                var options = ParseOptions(file);
                var tree = CSharpSyntaxTree.ParseText(text, options, path, Encoding.UTF8);
                var source = new BulkSyntax(index, tree);
                source.Index();
                // Restrict retained compiler objects before building semantic models.
                if (facts + source.FactCount > 65536) throw new InvalidDataException("batch-fact-budget");
                facts += source.FactCount;
                var scope = (cohort, options.LanguageVersion);
                if (!groups.TryGetValue(scope, out var group)) groups[scope] = group = new();
                group.Add(source);
            }
            catch (InvalidDataException error)
            {
                results[index] = Failure(path, error.Message);
            }
            catch (Exception error) when (error is ArgumentException or InvalidOperationException or JsonException)
            {
                results[index] = Failure(path, "invalid-source-options");
            }
            index++;
        }

        // Reuse only the trusted host's core library. No repository path is opened.
        MetadataReference? core = bind ? MetadataReference.CreateFromFile(typeof(object).Assembly.Location) : null;
        foreach (var group in groups.Values) Resolve(group, core, results);
        using var output = new BoundedOutput();
        JsonSerializer.Serialize(output, new { protocol = "atlas-roslyn-bulk-v1", files = results }, JsonOptions);
        output.WriteTo(Console.OpenStandardOutput());
        return 0;
    }

    /// <summary>Respect literal compiler symbols and reject unsupported language versions explicitly.</summary>
    private static CSharpParseOptions ParseOptions(JsonElement file)
    {
        var version = LanguageVersion.Preview;
        if (file.TryGetProperty("languageVersion", out var field) && field.GetString() is { Length: > 0 } value
            && !LanguageVersionFacts.TryParse(value, out version))
            throw new InvalidDataException("unsupported-language-version");
        var symbols = new List<string>();
        if (file.TryGetProperty("defines", out var values))
        {
            foreach (var item in values.EnumerateArray())
            {
                string symbol = item.GetString() ?? "";
                if (symbols.Count >= 512 || symbol.Length > 256 || !SyntaxFacts.IsValidIdentifier(symbol))
                    throw new InvalidDataException("invalid-define");
                symbols.Add(symbol);
            }
        }
        return new CSharpParseOptions(version, preprocessorSymbols: symbols);
    }

    /// <summary>Bind only to unique declarations in this captured project, target and compiler version.</summary>
    private static void Resolve(List<BulkSyntax> group, MetadataReference? core, object[] results)
    {
        CSharpCompilation? compilation = null;
        var targets = new Dictionary<(SyntaxTree, int), string>();
        if (core != null)
        {
            var trees = new List<SyntaxTree>();
            foreach (var file in group)
            {
                trees.Add(file.Tree);
                file.RegisterTargets(targets);
            }
            compilation = CSharpCompilation.Create("AtlasBulk", trees, new[] { core },
                new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary, concurrentBuild: false));
        }
        foreach (var file in group)
            results[file.IndexInRequest] = file.Describe(compilation?.GetSemanticModel(file.Tree), targets);
    }

    /// <summary>A rejected file cannot supply partial declarations or target IDs to another file.</summary>
    private static object Failure(string path, string reason) => new
    {
        path, ok = false, reason, nodes = Array.Empty<object>(), edges = Array.Empty<object>(), calls = Array.Empty<object>()
    };

    /// <summary>Prevent serialization of an oversized response or a partial JSON document to stdout.</summary>
    private sealed class BoundedOutput : MemoryStream
    {
        /// <summary>Limit synchronous array writes from the JSON serializer.</summary>
        public override void Write(byte[] buffer, int offset, int count)
        {
            if (Position + count > MaxBytes) throw new InvalidDataException("output-budget");
            base.Write(buffer, offset, count);
        }

        /// <summary>Apply the same byte limit to span writes.</summary>
        public override void Write(ReadOnlySpan<byte> buffer)
        {
            if (Position + buffer.Length > MaxBytes) throw new InvalidDataException("output-budget");
            base.Write(buffer);
        }
    }
}
