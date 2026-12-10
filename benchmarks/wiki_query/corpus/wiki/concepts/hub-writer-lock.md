# 쓰기 잠금 규약

적재 단계에서 단일 WriterLock을 단기 점유하고 atomic rename으로 반영합니다. 관련: [[strict-readonly-policy]].
