/** Цена с налогом и следующий шаг вычисления. */
export function normalize(raw: number) {
    const tax = 0.2;
    const amount = raw + tax;
    const doubled = amount * 2;
    return doubled;
}

/** Выбранный метод между вызывающим кодом и нормализацией. */
export function price(raw: number) {
    return normalize(raw);
}
