// Index the compact JSON subset written by snapshot_pages. Unsupported encodings,
// layouts and depths defer to Python's full decoder. Never use a partial table.
#include <cstddef>
#include <cstdint>
#include <cstring>

namespace {
class Rows {
    const char* data;
    std::size_t length;
    std::size_t pos = 0;

    // A zero byte is not a legal token in a JSON text.
    char next() const noexcept { return pos < length ? data[pos] : '\0'; }

    bool consume(char expected) noexcept {
        if (next() != expected) return false;
        ++pos;
        return true;
    }

    bool literal(const char* text, std::size_t size) noexcept {
        if (length - pos < size || std::memcmp(data + pos, text, size)) return false;
        pos += size;
        return true;
    }

    static bool digit(char c) noexcept { return c >= '0' && c <= '9'; }

    // Stay below Python's minimum configurable integer-string limit.
    bool digits() noexcept {
        const auto start = pos;
        while (digit(next())) ++pos;
        return pos > start && pos - start <= 512;
    }

    bool number() noexcept {
        consume('-');
        if (!consume('0') && !digits()) return false;
        if (consume('.') && !digits()) return false;
        if (consume('e') || consume('E')) {
            if (!consume('+')) consume('-');
            if (!digits()) return false;
        }
        return true;
    }

    // UTF-8 is checked by the caller. Check control bytes and all escapes here,
    // including those in fields that will not be materialized as Python objects.
    bool string() noexcept {
        if (!consume('"')) return false;
        while (pos < length) {
            const auto c = static_cast<unsigned char>(data[pos++]);
            if (c == '"') return true;
            if (c < 32) return false;
            if (c != '\\') continue;
            if (consume('u')) {
                for (int i = 0; i < 4; ++i) {
                    const auto h = next();
                    if (!digit(h) && !(h >= 'a' && h <= 'f') && !(h >= 'A' && h <= 'F'))
                        return false;
                    ++pos;
                }
            } else {
                if (!next() || !std::strchr("\"\\/bfnrt", next())) return false;
                ++pos;
            }
        }
        return false;
    }

    // Validate every nested value without allocating an object tree.
    bool value(unsigned depth) noexcept {
        if (depth > 64) return false;
        switch (next()) {
        case '"': return string();
        case 'n': return literal("null", 4);
        case 't': return literal("true", 4);
        case 'f': return literal("false", 5);
        case '[':
        case '{': {
            const bool object = data[pos++] == '{';
            const char end = object ? '}' : ']';
            if (consume(end)) return true;
            do {
                if (object && (!string() || !consume(':'))) return false;
                if (!value(depth + 1)) return false;
            } while (consume(','));
            return consume(end);
        }
        default: return number();
        }
    }

public:
    Rows(const char* bytes, std::size_t size) noexcept : data(bytes), length(size) {}

    // Each start includes its opening brace. The sentinel follows the final ']'.
    bool index(std::uint32_t* starts, std::size_t count) noexcept {
        if (!consume('[')) return false;
        for (std::size_t i = 0; i < count; ++i) {
            starts[i] = static_cast<std::uint32_t>(pos);
            if (next() != '{' || !value(0)) return false;
            if (!consume(i + 1 == count ? ']' : ',')) return false;
        }
        starts[count] = static_cast<std::uint32_t>(pos);
        return pos == length;
    }
};
}  // namespace

#if defined(_WIN32)
#define ATLAS_EXPORT __declspec(dllexport)
#else
#define ATLAS_EXPORT __attribute__((visibility("default")))
#endif

// Borrow disjoint input and output buffers only for this call. A nonzero return
// requests the standard decoder, which decides whether to accept the page.
extern "C" ATLAS_EXPORT int atlas_page_offsets_v1(const char* data, std::size_t bytes,
                                                 std::uint32_t* starts, std::size_t capacity) noexcept {
    if (!data || !starts || bytes < 4 || bytes > (16u << 20) || capacity < 2 || capacity > 1025)
        return 1;
    const auto src = reinterpret_cast<std::uintptr_t>(data);
    const auto dst = reinterpret_cast<std::uintptr_t>(starts);
    if (dst % alignof(std::uint32_t)) return 1;
    if (dst >= src ? dst - src < bytes : src - dst < capacity * sizeof(*starts)) return 1;
    return Rows(data, bytes).index(starts, capacity - 1) ? 0 : 1;
}
