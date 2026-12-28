// Weighted grouping uses sorted numeric ranks of the original string IDs.
// Only fixed-width numbers cross this boundary. No pointers survive the call.
#include <algorithm>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <vector>

#if defined(_WIN32)
#define ATLAS_EXPORT __declspec(dllexport)
#else
#define ATLAS_EXPORT __attribute__((visibility("default")))
#endif

namespace {
using Word = std::uint64_t;
constexpr Word weight_mask = 31;
constexpr Word target_mask = (Word{1} << 27) - 1;

// Compare relative addresses to avoid wraparound when checking buffer aliasing.
bool overlap(std::uintptr_t a, std::size_t a_size, std::uintptr_t b, std::size_t b_size) noexcept {
    return a >= b ? a - b < b_size : b - a < a_size;
}

// Validate packed endpoints and tenths before writing to either output array.
bool valid_records(const Word* pairs, std::size_t count,
                   const std::uint8_t* external, std::size_t nodes) noexcept {
    for (std::size_t i = 0; i < nodes; ++i) {
        if (external[i] > 1) return false;
    }
    for (std::size_t i = 0; i < count; ++i) {
        const Word packed = pairs[i];
        const Word left = packed >> 32;
        const Word right = (packed >> 5) & target_mask;
        const Word weight = packed & weight_mask;
        if (left >= right || right >= nodes) return false;
        if (weight != 6 && weight != 10 && weight != 20) return false;
    }
    return true;
}

// Sort first so integer addition and degree counts are independent of input order.
// Write one canonical (left << 32 | right) key per pair for mmap and NetworkX.
std::size_t aggregate(Word* pairs, std::size_t count, double* weights,
                      std::vector<std::uint32_t>& degree) {
    std::sort(pairs, pairs + count);
    std::size_t out = 0;
    std::size_t pos = 0;
    while (pos < count) {
        const Word key = pairs[pos] >> 5;
        Word sum = 0;
        do {
            sum += pairs[pos++] & weight_mask;
        } while (pos < count && (pairs[pos] >> 5) == key);
        const Word left = key >> 27;
        const Word right = key & target_mask;
        ++degree[left];
        ++degree[right];
        pairs[out] = (left << 32) | right;
        weights[out++] = static_cast<double>(sum) / 10.0;
    }
    return out;
}

// External hubs weaken a link once, using the smaller of its two endpoint factors.
void attenuate(const Word* pairs, std::size_t count, double* weights,
               const std::uint8_t* external, const std::vector<std::uint32_t>& degree) {
    std::vector<double> factor(degree.size(), 1.0);
    for (std::size_t i = 0; i < degree.size(); ++i) {
        if (external[i] && degree[i] > 20) factor[i] = std::sqrt(20.0 / degree[i]);
    }
    for (std::size_t i = 0; i < count; ++i) {
        const Word key = pairs[i];
        weights[i] *= std::min(factor[key >> 32], factor[key & 0xffffffffu]);
    }
}
}  // namespace

/**
 * Reduce disjoint caller-owned arrays in place within the Atlas snapshot limits.
 * @param[in,out] pairs Packed ranks and integer tenths, replaced by ordered keys.
 * @param count Number of readable and writable 64-bit words in pairs.
 * @param external One byte per node, 1 for external nodes and 0 otherwise.
 * @param nodes Number of sorted node IDs.
 * @param[out] weights One double per output key, in the same order.
 * @param capacity Number of writable doubles, at least count.
 * @return Unique pair count, or a negative error. Discard both outputs on error.
 */
extern "C" ATLAS_EXPORT std::int64_t atlas_grouping_weights_v1(
    Word* pairs, std::size_t count, const std::uint8_t* external, std::size_t nodes,
    double* weights, std::size_t capacity) noexcept {
    if (nodes > 3000000 || count > 8000000 || count > capacity) return -1;
    if (nodes && !external) return -1;
    if (!count) return 0;
    if (nodes < 2 || !pairs || !weights) return -1;
    const auto keys = reinterpret_cast<std::uintptr_t>(pairs);
    const auto flags = reinterpret_cast<std::uintptr_t>(external);
    const auto output = reinterpret_cast<std::uintptr_t>(weights);
    const auto key_bytes = count * sizeof(*pairs);
    const auto output_bytes = count * sizeof(*weights);
    if (keys % alignof(Word) || output % alignof(double)) return -1;
    if (overlap(keys, key_bytes, output, output_bytes) ||
        overlap(keys, key_bytes, flags, nodes) || overlap(output, output_bytes, flags, nodes)) return -1;
    if (!valid_records(pairs, count, external, nodes)) return -2;
    try {
        std::vector<std::uint32_t> degree(nodes);
        const auto out = aggregate(pairs, count, weights, degree);
        attenuate(pairs, out, weights, external, degree);
        return static_cast<std::int64_t>(out);
    } catch (...) {
        return -3;
    }
}
