using System.Reflection.Metadata;
using System.Reflection.Metadata.Ecma335;
using System.Reflection.PortableExecutable;
using System.Text.Json;
using ICSharpCode.Decompiler.Documentation;
using ICSharpCode.Decompiler.Metadata;

namespace Atlas.Artifacts;

/// <summary>One read-only operation per process. All paths originate in the host's staging area.</summary>
internal static class Program
{
    private const int CatalogLimit = 20000;

    /// <summary>Write a single bounded UTF-8 JSON result and use nonzero status on rejection.</summary>
    public static int Main(string[] args)
    {
        if (args.Length is not (2 or 3)) return 2;
        try
        {
            using var input = File.OpenRead(args[0]);
            using var image = new PEFile("input.dll", input, PEStreamOptions.PrefetchEntireImage);
            var result = Describe(image, args[1], args.Length == 3 ? args[2] : null);
            byte[] json = JsonSerializer.SerializeToUtf8Bytes(result);
            if (json.Length > 16 * 1024 * 1024) return 3;
            Console.OpenStandardOutput().Write(json);
            return 0;
        }
        catch (Exception)
        {
            // Neither paths nor compiler messages from an untrusted image enter the host log.
            Console.Error.WriteLine("managed-image-unreadable");
            return 1;
        }
    }

    /// <summary>Catalog definitions without reading IL. An exact module and token select one body.</summary>
    private static object Describe(PEFile image, string selected, string? pdb)
    {
        var reader = image.Metadata;
        var mvid = reader.GetGuid(reader.GetModuleDefinition().Mvid);
        if (mvid == Guid.Empty) throw new BadImageFormatException();
        var diagnostics = new List<string>();
        var symbols = new List<object>();
        bool isReference = image.IsReferenceAssembly();
        using var source = new SourcePoints(image.Reader, pdb, diagnostics);
        // Budget encoded labels separately from the hard cap on the entire JSON response.
        // CLR signatures often include generic characters escaped by System.Text.Json.
        int labelBytes = 0;
        foreach (var method in SelectMethods(reader, mvid, selected))
        {
            int token = MetadataTokens.GetToken(method);
            string id = $"{mvid:N}-{token:x8}";
            string name = Signature(image, method, diagnostics);
            labelBytes += JsonEncodedText.Encode(name).EncodedUtf8Bytes.Length;
            if (symbols.Count >= CatalogLimit || labelBytes > 4 * 1024 * 1024)
            {
                diagnostics.Add("catalog-truncated");
                break;
            }
            var metadata = new Dictionary<string, object> { ["mvid"] = mvid, ["token"] = token };
            var representations = new Dictionary<string, string>();
            source.Attach(method, metadata);
            if (selected != "-")
            {
                if (isReference) diagnostics.Add("reference-assembly-no-implementation");
                else MethodViews.Read(image, method, metadata, representations, diagnostics);
            }
            symbols.Add(new { id, name, kind = "method", metadata, representations });
        }
        if (selected != "-" && symbols.Count == 0) diagnostics.Add("method-not-found");
        var headers = image.Reader.PEHeaders;
        var flags = headers.CorHeader!.Flags;
        bool anyCpu = headers.CoffHeader.Machine == Machine.I386 &&
                      flags.HasFlag(CorFlags.ILOnly) && !flags.HasFlag(CorFlags.Requires32Bit);
        return new
        {
            format = "dotnet",
            architecture = anyCpu ? "AnyCPU" : headers.CoffHeader.Machine.ToString(),
            symbols, diagnostics,
            metadata = new {
                mvid, methodCount = reader.MethodDefinitions.Count, isReference,
                targetFramework = image.DetectTargetFrameworkId(),
                hasNativeHeader = headers.CorHeader.ManagedNativeHeaderDirectory.Size > 0,
                pdb = source.Status, resolver = "module-only",
                engine = typeof(PEFile).Assembly.GetName().Version?.ToString(),
                coordinates = "IL bytes from method start, line/column 1-based UTF-16, exclusive ends"
            }
        };
    }

    /// <summary>Resolve a canonical MethodDef token directly without replaying a large catalog.</summary>
    private static IEnumerable<MethodDefinitionHandle> SelectMethods(MetadataReader reader, Guid mvid, string key)
    {
        if (key == "-") return reader.MethodDefinitions;
        if (key.Length != 41 || !int.TryParse(key.AsSpan(33), System.Globalization.NumberStyles.HexNumber,
            System.Globalization.CultureInfo.InvariantCulture, out int token)) return [];
        int row = token & 0x00ffffff;
        if (row < 1 || row > reader.MethodDefinitions.Count) return [];
        var method = MetadataTokens.MethodDefinitionHandle(row);
        return key == $"{mvid:N}-{MetadataTokens.GetToken(method):x8}" ? [method] : [];
    }

    /// <summary>A readable signature is a display label. Truncation never changes the lookup key.</summary>
    private static string Signature(PEFile image, MethodDefinitionHandle method, List<string> diagnostics)
    {
        string name;
        try
        {
            name = IdStringProvider.GetIdString(image, method);
            if (name.StartsWith("M:", StringComparison.Ordinal)) name = name[2..];
        }
        catch (Exception)
        {
            var reader = image.Metadata;
            name = reader.GetString(reader.GetMethodDefinition(method).Name);
            if (!diagnostics.Contains("signature-incomplete")) diagnostics.Add("signature-incomplete");
        }
        if (name.Length <= 512) return name;
        if (!diagnostics.Contains("signature-truncated")) diagnostics.Add("signature-truncated");
        return name[..511] + "…";
    }
}
