"""Extraction templates and field metadata for ResearchFlow P3.

Two composable templates are provided:

- ``general_research_v1``: 19 general research fields (metadata, background,
  methods, results, limitations).
- ``sensor_ml_v1``: MEMS / differential pressure sensor + machine-learning
  temperature compensation template with 4 groups (sensor, algorithm,
  experiment, metrics).

All field metadata carry the same required keys:
``field, label, group, valueType, queryHints, preferredSections, isMetric,
allowMultiExperiment``.  Extraction status is 5-state:
``reported / not_reported / uncertain / conflicting / not_applicable``.
Human verification status starts at ``pending`` and is never set by the
schema helpers.
"""

from __future__ import annotations

import copy

TEMPLATE_VERSION = "1.0"

EXTRACTION_STATUSES = (
    "reported",
    "not_reported",
    "uncertain",
    "conflicting",
    "not_applicable",
)

VERIFICATION_STATUSES = (
    "pending",
    "accepted",
    "edited",
    "rejected",
    "disputed",
)

VALUE_TYPES = ("text", "numeric", "unit_numeric", "boolean", "list", "enum")

DEFAULT_TEMPLATE_ID = "sensor_ml_v1"

_SECTIONS = [
    "Abstract",
    "Introduction",
    "Related Work",
    "Methodology",
    "Experimental Setup",
    "Results",
    "Discussion",
    "Conclusion",
]


def _field(
    field,
    label,
    group,
    value_type,
    query_hints,
    preferred_sections=None,
    *,
    is_metric=False,
    allow_multi_experiment=True,
    description="",
    aliases=(),
    options=None,
):
    if value_type not in VALUE_TYPES:
        raise ValueError(f"无效的 valueType: {value_type}")
    meta = {
        "field": field,
        "label": label,
        "group": group,
        "valueType": value_type,
        "queryHints": list(query_hints),
        "preferredSections": list(preferred_sections or _SECTIONS),
        "isMetric": bool(is_metric),
        "allowMultiExperiment": bool(allow_multi_experiment),
        "description": description or label,
        "aliases": list(aliases),
    }
    if options is not None:
        meta["options"] = list(options)
    return meta


# ---------------------------------------------------------------------------
# general_research_v1 (19 fields)
# ---------------------------------------------------------------------------

_GENERAL_FIELDS = [
    _field(
        "title", "论文标题", "metadata", "text",
        ["论文标题", "题目", "title", "paper title", "article title"],
        ["Abstract"], allow_multi_experiment=False,
        aliases=("题目", "paper_title", "paperTitle"),
    ),
    _field(
        "authors", "作者", "metadata", "list",
        ["作者", "作者列表", "authors", "author list", "byline"],
        ["Abstract"], allow_multi_experiment=False,
        aliases=("author", "作者列表"),
    ),
    _field(
        "year", "发表年份", "metadata", "numeric",
        ["年份", "发表年份", "出版年", "year", "publication year", "published"],
        ["Abstract"], allow_multi_experiment=False,
        aliases=("publication_year", "publicationYear", "发表年份"),
    ),
    _field(
        "venue", "期刊/会议", "metadata", "text",
        ["期刊", "会议", "期刊或会议", "发表于", "venue", "journal", "conference", "proceedings"],
        ["Abstract"], allow_multi_experiment=False,
        aliases=("journal", "conference", "期刊或会议"),
    ),
    _field(
        "doi", "DOI", "metadata", "text",
        ["DOI", "doi", "数字对象标识符", "doi:"],
        ["Abstract"], allow_multi_experiment=False,
        aliases=("DOI", "digital object identifier"),
    ),
    _field(
        "research_background", "研究背景", "background", "text",
        ["研究背景", "背景", "问题背景", "research background", "background", "motivation"],
        ["Abstract", "Introduction"],
        aliases=("background", "研究背景"),
    ),
    _field(
        "research_question", "研究问题", "background", "text",
        ["研究问题", "科学问题", "待解决问题", "research question", "research questions", "problem statement"],
        ["Abstract", "Introduction"],
        aliases=("research_questions", "研究问题"),
    ),
    _field(
        "research_objective", "研究目标", "background", "text",
        ["研究目标", "目的", "目标", "research objective", "objective", "aim", "goal"],
        ["Abstract", "Introduction"],
        aliases=("objective", "aim", "研究目标"),
    ),
    _field(
        "research_method", "研究方法", "methods", "text",
        ["研究方法", "方法", "方法学", "research method", "methodology", "method", "approach"],
        ["Methodology", "Experimental Setup"],
        aliases=("method", "methodology", "研究方法"),
    ),
    _field(
        "experimental_design", "实验设计", "methods", "text",
        ["实验设计", "实验方案", "实验设置", "experimental design", "experimental setup", "study design"],
        ["Methodology", "Experimental Setup"],
        aliases=("experimentalDesign", "实验设计"),
    ),
    _field(
        "data_source", "数据来源", "methods", "text",
        ["数据来源", "数据集", "数据", "data source", "dataset", "data source and collection"],
        ["Methodology", "Experimental Setup"],
        aliases=("dataset", "data_source", "数据来源"),
    ),
    _field(
        "study_subject", "研究对象", "methods", "text",
        ["研究对象", "研究样本", "对象", "study subject", "study subjects", "subject", "participants"],
        ["Abstract", "Methodology", "Experimental Setup"],
        aliases=("subjects", "study_subject", "研究对象"),
    ),
    _field(
        "sample_size", "样本量", "methods", "text",
        ["样本量", "样本数", "样本量大小", "sample size", "sample sizes", "number of samples"],
        ["Methodology", "Experimental Setup"],
        aliases=("sampleSize", "sample size", "样本量"),
    ),
    _field(
        "baseline_methods", "基线/对比方法", "methods", "list",
        ["基线方法", "对比方法", "对照方法", "baseline", "baseline methods", "comparison methods", "compared with"],
        ["Methodology", "Experimental Setup", "Results"],
        aliases=("baselineMethods", "baseline", "基线方法"),
    ),
    _field(
        "primary_metrics", "主要评价指标", "results", "list",
        ["评价指标", "指标", "主要指标", "metrics", "evaluation metrics", "performance metrics", "outcome measures"],
        ["Methodology", "Results"],
        aliases=("primaryMetrics", "metrics", "评价指标"),
    ),
    _field(
        "main_results", "主要结果", "results", "text",
        ["主要结果", "结果", "主要发现", "main results", "results", "findings", "key results"],
        ["Results", "Conclusion"],
        aliases=("results", "mainResults", "主要结果"),
    ),
    _field(
        "key_innovations", "主要创新点", "results", "list",
        ["创新点", "主要贡献", "贡献", "contributions", "key innovations", "novelty", "innovations"],
        ["Abstract", "Introduction", "Conclusion"],
        aliases=("innovations", "contributions", "创新点"),
    ),
    _field(
        "author_limitations", "作者报告的局限", "limitations", "list",
        ["研究局限", "局限性", "不足", "limitations", "limitation", "study limitations", "shortcomings"],
        ["Discussion", "Conclusion"],
        aliases=("limitations", "authorLimitations", "研究局限"),
    ),
    _field(
        "future_work", "未来工作", "limitations", "list",
        ["未来工作", "展望", "研究空白", "future work", "future research", "research gaps", "open problems"],
        ["Discussion", "Conclusion"],
        aliases=("futureWork", "研究空白", "未来工作"),
    ),
]


# ---------------------------------------------------------------------------
# sensor_ml_v1 (4 groups: sensor / algorithm / experiment / metrics)
# ---------------------------------------------------------------------------

_SENSOR_FIELDS = [
    _field(
        "sensor_type", "传感器类型", "sensor", "text",
        ["传感器类型", "压阻式", "电容式", "谐振式", "压阻", "电容", "谐振",
         "sensor type", "piezoresistive", "capacitive", "resonant", "MEMS sensor"],
        ["Abstract", "Introduction", "Methodology", "Experimental Setup"],
        aliases=("sensorType", "sensor type", "传感器类型"),
    ),
    _field(
        "pressure_type", "压力类型", "sensor", "text",
        ["压力类型", "差压", "绝压", "表压", "压差",
         "pressure type", "differential pressure", "absolute pressure", "gauge pressure"],
        ["Abstract", "Introduction", "Experimental Setup"],
        aliases=("pressureType", "pressure type", "压力类型"),
    ),
    _field(
        "measurement_range", "量程/压力范围", "sensor", "text",
        ["量程", "满量程", "压力范围", "测量范围", "range", "full-scale range",
         "measurement range", "pressure range", "full scale"],
        ["Methodology", "Experimental Setup"],
        aliases=("range", "measurementRange", "量程", "满量程范围"),
    ),
    _field(
        "temperature_range", "温度范围", "sensor", "text",
        ["温度范围", "工作温度范围", "工作温区", "宽温区", "温度区间", "温区",
         "temperature range", "operating temperature", "thermal cycling", "wide temperature range"],
        ["Abstract", "Methodology", "Experimental Setup", "Results"],
        aliases=("temperatureRange", "operating_temperature_range", "温度范围", "工作温区"),
    ),
    _field(
        "reference_instrument", "参考仪器/标定装置", "sensor", "text",
        ["参考仪器", "标准器", "参考压力", "恒温箱", "标定压力台架", "压力台架", "实验平台",
         "reference instrument", "pressure reference", "thermal chamber",
         "temperature-controlled chamber", "calibrated pressure reference", "test bench"],
        ["Methodology", "Experimental Setup"],
        aliases=("referenceInstrument", "reference instrument", "参考仪器", "标定装置"),
    ),
    _field(
        "reference_uncertainty", "参考仪器不确定度/精度", "sensor", "unit_numeric",
        ["不确定度", "精度", "分辨力", "参考不确定度", "温度控制精度",
         "uncertainty", "reference uncertainty", "accuracy", "resolution",
         "calibration uncertainty", "k = 2"],
        ["Methodology", "Experimental Setup"],
        aliases=("referenceUncertainty", "uncertainty", "不确定度", "精度"),
    ),
]

_ALGORITHM_FIELDS = [
    _field(
        "algorithm_type", "算法类型", "algorithm", "list",
        ["算法", "算法类型", "模型", "机器学习", "神经网络", "MLP", "RBF", "SVR", "LSTM",
         "RLS", "Polynomial", "多项式拟合", "支持向量回归", "递归最小二乘", "多层感知机",
         "algorithm", "algorithm type", "machine learning", "neural network", "model"],
        ["Abstract", "Introduction", "Methodology"],
        aliases=("algorithmType", "algorithm", "算法类型", "算法"),
    ),
    _field(
        "input_features", "输入特征", "algorithm", "list",
        ["输入特征", "输入变量", "输入参数", "特征", "输入层",
         "input features", "input variables", "inputs", "input layer", "features"],
        ["Methodology", "Experimental Setup"],
        aliases=("inputFeatures", "features", "输入特征"),
    ),
    _field(
        "model_structure", "模型结构", "algorithm", "text",
        ["模型结构", "网络结构", "网络层数", "隐藏层", "神经元", "激活函数", "核函数",
         "model structure", "network architecture", "hidden layer", "neurons",
         "activation function", "layers", "kernel function", "RBF kernel"],
        ["Methodology"],
        aliases=("modelStructure", "network_structure", "模型结构", "网络结构"),
    ),
    _field(
        "hyperparameters", "超参数/训练设置", "algorithm", "text",
        ["超参数", "学习率", "迭代次数", "优化器", "批量大小", "惩罚系数", "损失函数",
         "hyperparameters", "learning rate", "epochs", "optimizer", "batch size",
         "regularization", "epsilon", "loss function", "Adam"],
        ["Methodology", "Experimental Setup"],
        aliases=("hyperparameters", "training_settings", "超参数", "训练设置"),
    ),
    _field(
        "training_samples", "训练/标定样本量", "algorithm", "unit_numeric",
        ["训练样本", "标定样本", "仿真样本", "训练集", "样本数",
         "training samples", "calibration samples", "training set", "sample count", "samples"],
        ["Methodology", "Experimental Setup"],
        aliases=("trainingSamples", "training samples", "标定样本", "训练样本"),
    ),
    _field(
        "online_update", "在线更新机制", "algorithm", "text",
        ["在线更新", "在线自适应", "在线校准", "部署后更新", "静态离线标定", "离线标定",
         "online update", "online calibration", "online adaptive calibration",
         "after deployment", "offline calibration", "static calibration", "parameter update"],
        ["Abstract", "Introduction", "Methodology", "Discussion"],
        aliases=("onlineUpdate", "online calibration", "在线更新机制", "在线校准"),
    ),
    _field(
        "update_frequency", "更新频率/周期", "algorithm", "unit_numeric",
        ["更新频率", "更新周期", "刷新频率", "每隔", "每 5 分钟",
         "update frequency", "update rate", "refresh interval", "every 5 minutes", "interval"],
        ["Methodology", "Experimental Setup", "Results"],
        aliases=("updateFrequency", "update interval", "更新频率"),
    ),
]

_EXPERIMENT_FIELDS = [
    _field(
        "experiment_type", "实验类型", "experiment", "enum",
        ["实验类型", "台架实验", "真实台架", "台架", "有限元仿真", "仿真", "实测",
         "experiment type", "bench experiment", "bench test", "real sensor experiment",
         "simulation", "finite element simulation", "COMSOL"],
        ["Abstract", "Methodology", "Experimental Setup", "Results"],
        aliases=("experimentType", "experiment type", "实验类型"),
        options=("bench", "simulation", "field", "unknown"),
    ),
    _field(
        "experiment_setup", "实验平台/装置", "experiment", "text",
        ["实验平台", "实验装置", "实验设置", "标定平台", "恒温箱", "压力台架", "硬件平台",
         "experimental setup", "experiment setup", "calibration setup", "test bench",
         "thermal chamber", "apparatus", "hardware setup"],
        ["Methodology", "Experimental Setup"],
        aliases=("experimentSetup", "experimental setup", "实验平台", "实验装置"),
    ),
    _field(
        "test_conditions", "测试条件", "experiment", "text",
        ["测试条件", "实验条件", "温度点", "稳定时间", "采样率", "热循环", "持续",
         "test conditions", "experimental conditions", "temperature points",
         "stabilization time", "sampling rate", "thermal cycling", "72 hours"],
        ["Methodology", "Experimental Setup"],
        aliases=("testConditions", "test conditions", "测试条件"),
    ),
    _field(
        "sample_count", "样本量/样本数", "experiment", "unit_numeric",
        ["样本量", "样本数", "标定样本", "测试样本", "样本总数",
         "sample count", "number of samples", "sample size", "samples"],
        ["Methodology", "Experimental Setup"],
        aliases=("sampleCount", "sample size", "样本量", "样本数"),
    ),
    _field(
        "validation_methods", "验证方式", "experiment", "list",
        ["验证方式", "独立测试", "测试集", "跨器件", "跨传感器", "跨时间", "消融实验", "消融", "漂移跟踪",
         "validation", "independent test", "test set", "cross-device", "cross-sensor",
         "cross-time", "ablation", "drift tracking", "long-term"],
        ["Methodology", "Experimental Setup", "Results", "Discussion"],
        aliases=("validationMethods", "validation", "验证方式"),
    ),
    _field(
        "baseline_methods", "对比基线方法", "experiment", "list",
        ["基线", "对比方法", "基线方法", "多项式拟合", "查表法", "传统方法", "作为对比",
         "baseline", "baseline methods", "comparison", "compared with", "polynomial fitting",
         "lookup table", "linear fit"],
        ["Methodology", "Experimental Setup", "Results"],
        aliases=("baselineMethods", "baseline", "对比基线"),
    ),
]

_METRIC_FIELDS = [
    _field(
        "mae", "平均绝对误差 (MAE)", "metrics", "unit_numeric",
        ["MAE", "平均绝对误差", "mean absolute error"],
        ["Results", "Abstract"], is_metric=True,
        aliases=("MAE", "mean absolute error", "平均绝对误差"),
    ),
    _field(
        "rmse", "均方根误差 (RMSE)", "metrics", "unit_numeric",
        ["RMSE", "均方根误差", "root mean square error", "root mean squared error"],
        ["Results", "Abstract"], is_metric=True,
        aliases=("RMSE", "root mean square error", "均方根误差"),
    ),
    _field(
        "mse", "均方误差 (MSE)", "metrics", "unit_numeric",
        ["MSE", "均方误差", "mean squared error", "mean square error"],
        ["Results", "Abstract"], is_metric=True,
        aliases=("MSE", "mean squared error", "均方误差"),
    ),
    _field(
        "r2", "决定系数 (R²)", "metrics", "numeric",
        ["R2", "R²", "R-squared", "决定系数", "拟合优度", "coefficient of determination"],
        ["Results", "Abstract"], is_metric=True,
        aliases=("R2", "R²", "r_squared", "决定系数", "R-squared"),
    ),
    _field(
        "max_error", "最大误差 (Max Error)", "metrics", "unit_numeric",
        ["最大误差", "最大绝对误差", "最大残差", "Max Error", "maximum error",
         "maximum residual", "max error", "max residual"],
        ["Results", "Abstract"], is_metric=True,
        aliases=("maxError", "Max Error", "maximum error", "最大误差"),
    ),
    _field(
        "p95_error", "95 分位误差 (P95)", "metrics", "unit_numeric",
        ["P95", "P95 误差", "95 分位", "95th percentile", "95th percentile error"],
        ["Results"], is_metric=True,
        aliases=("p95Error", "P95", "95th percentile", "P95 误差"),
    ),
    _field(
        "full_scale_error", "相对满量程误差 (%FS)", "metrics", "unit_numeric",
        ["满量程误差", "相对满量程误差", "相对误差", "%FS", "% FS",
         "full-scale error", "full scale error", "relative error", "percent full scale"],
        ["Results", "Abstract"], is_metric=True,
        aliases=("fullScaleError", "fs_error", "满量程误差", "%FS"),
    ),
    _field(
        "zero_drift", "零点漂移", "metrics", "unit_numeric",
        ["零点漂移", "零漂", "残余零漂", "zero drift", "zero-point drift", "residual zero drift"],
        ["Results", "Experimental Setup"], is_metric=True,
        aliases=("zeroDrift", "zero drift", "零点漂移", "零漂"),
    ),
    _field(
        "temp_coefficient", "温度系数/温漂系数", "metrics", "unit_numeric",
        ["温度系数", "温漂系数", "温度漂移系数", "temperature coefficient",
         "temperature drift coefficient", "temp coefficient", "TC"],
        ["Results"], is_metric=True,
        aliases=("tempCoefficient", "temperature coefficient", "温度系数", "温漂系数"),
    ),
    _field(
        "inference_latency", "推理延迟", "metrics", "unit_numeric",
        ["推理延迟", "推理时间", "延迟", "latency", "inference latency", "inference time"],
        ["Results", "Experimental Setup"], is_metric=True,
        aliases=("inferenceLatency", "inference latency", "latency", "推理延迟"),
    ),
    _field(
        "memory_footprint", "内存占用/存储开销", "metrics", "unit_numeric",
        ["内存占用", "内存开销", "存储占用", "memory footprint", "memory usage", "memory consumption"],
        ["Results", "Experimental Setup"], is_metric=True,
        aliases=("memoryFootprint", "memory footprint", "memory usage", "内存占用"),
    ),
    _field(
        "power_consumption", "功耗", "metrics", "unit_numeric",
        ["功耗", "整机功耗", "功率消耗", "power consumption", "power dissipation", "power budget"],
        ["Results", "Experimental Setup"], is_metric=True,
        aliases=("powerConsumption", "power consumption", "功耗"),
    ),
    _field(
        "mcu_platform", "MCU/嵌入式平台", "metrics", "text",
        ["MCU", "微控制器", "单片机", "主控芯片", "STM32", "ESP32", "MSP430",
         "microcontroller", "embedded platform", "processor", "Cortex-M"],
        ["Methodology", "Experimental Setup", "Results"], is_metric=False,
        aliases=("mcuPlatform", "mcu", "MCU", "微控制器", "嵌入式平台"),
    ),
    _field(
        "flash_usage", "Flash 占用", "metrics", "unit_numeric",
        ["Flash 占用", "Flash 用量", "程序存储", "flash usage", "flash memory", "flash footprint"],
        ["Results", "Experimental Setup"], is_metric=True,
        aliases=("flashUsage", "flash usage", "Flash 占用"),
    ),
    _field(
        "ram_usage", "RAM 占用", "metrics", "unit_numeric",
        ["RAM 占用", "RAM 用量", "运行内存", "ram usage", "ram footprint", "SRAM"],
        ["Results", "Experimental Setup"], is_metric=True,
        aliases=("ramUsage", "ram usage", "RAM 占用"),
    ),
    _field(
        "update_energy", "单次更新能耗", "metrics", "unit_numeric",
        ["更新能耗", "单次更新能量", "每次校准能量", "update energy", "energy per update",
         "energy per calibration step", "average update energy"],
        ["Results", "Experimental Setup"], is_metric=True,
        aliases=("updateEnergy", "update energy", "更新能耗"),
    ),
]


_TEMPLATES = {
    "general_research_v1": {
        "templateId": "general_research_v1",
        "version": TEMPLATE_VERSION,
        "label": "通用科研文献结构化提取（19 字段）",
        "description": "面向一般科研论文的 19 字段通用提取模板：元数据、研究背景、方法、结果与局限。",
        "groups": [
            {"group": "metadata", "label": "文献元数据"},
            {"group": "background", "label": "研究背景"},
            {"group": "methods", "label": "研究方法"},
            {"group": "results", "label": "结果与创新"},
            {"group": "limitations", "label": "局限与未来工作"},
        ],
        "fields": _GENERAL_FIELDS,
    },
    "sensor_ml_v1": {
        "templateId": "sensor_ml_v1",
        "version": TEMPLATE_VERSION,
        "label": "MEMS/差压传感器机器学习补偿提取（4 组）",
        "description": (
            "面向 MEMS/差压/压力传感器与机器学习温度补偿/在线校准论文的 4 组字段模板："
            "sensor（传感器与参考仪器）、algorithm（算法与更新机制）、"
            "experiment（台架/仿真与验证方式）、metrics（误差与嵌入式指标）。"
        ),
        "groups": [
            {"group": "sensor", "label": "传感器与参考仪器"},
            {"group": "algorithm", "label": "算法与在线更新"},
            {"group": "experiment", "label": "实验设计与验证"},
            {"group": "metrics", "label": "指标与嵌入式部署"},
        ],
        "fields": _SENSOR_FIELDS + _ALGORITHM_FIELDS + _EXPERIMENT_FIELDS + _METRIC_FIELDS,
    },
}


class _TemplateList(list):
    """List of template summaries that also supports id membership checks."""

    def __contains__(self, item):
        if isinstance(item, str):
            return any(
                isinstance(entry, dict)
                and (entry.get("templateId") == item or entry.get("id") == item)
                for entry in self
            )
        return super().__contains__(item)


_EXTRA_ALIASES = {
    "sensor_type": ("sensorType", "sensor", "sensor_category", "sensorCategory"),
    "pressure_type": ("pressureType", "pressure_kind"),
    "measurement_range": ("range", "measurementRange", "full_scale_range", "fullScaleRange", "pressure_range"),
    "temperature_range": ("temperatureRange", "operating_temperature_range", "operatingTemperatureRange", "temp_range"),
    "reference_instrument": ("referenceInstrument", "reference_device", "standard_instrument", "calibration_setup"),
    "reference_uncertainty": ("referenceUncertainty", "uncertainty", "reference_accuracy", "accuracy"),
    "algorithm_type": ("algorithmType", "algorithm", "model_type", "modelType", "learning_algorithm"),
    "input_features": ("inputFeatures", "features", "input_variables", "inputVariables"),
    "model_structure": ("modelStructure", "network_structure", "networkStructure", "architecture"),
    "hyperparameters": ("hyper_params", "hyperParams", "training_settings", "trainingSettings"),
    "training_samples": ("trainingSamples", "calibration_samples", "calibrationSamples", "training_sample_count"),
    "online_update": ("onlineUpdate", "online_update_mechanism", "update_mechanism", "online_calibration"),
    "update_frequency": ("updateFrequency", "refresh_interval", "refreshInterval", "update_interval"),
    "experiment_type": ("experimentType", "test_type", "testType"),
    "experiment_setup": ("experimentSetup", "experimental_setup", "experimentalSetup", "setup"),
    "test_conditions": ("testConditions", "test_condition", "conditions"),
    "sample_count": ("sampleCount", "sample_size", "sampleSize"),
    "validation_methods": ("validationMethods", "validation", "evaluation_methods"),
    "baseline_methods": ("baselineMethods", "baseline", "comparison_methods", "comparison_baselines", "baselines"),
    "mae": ("MAE", "mean_absolute_error"),
    "rmse": ("RMSE", "root_mean_square_error", "root_mean_squared_error"),
    "mse": ("MSE", "mean_squared_error"),
    "r2": ("R2", "R²", "r_squared", "r-squared", "coefficient_of_determination"),
    "max_error": ("maxError", "MaxError", "maximum_error", "maximumError"),
    "p95_error": ("p95Error", "P95", "p95"),
    "full_scale_error": ("fullScaleError", "fs_error", "percent_full_scale", "FS_error"),
    "zero_drift": ("zeroDrift", "zero_point_drift", "zeroPointDrift"),
    "temp_coefficient": ("tempCoefficient", "temperature_coefficient", "temperatureCoefficient", "temperature_drift_coefficient"),
    "inference_latency": ("inferenceLatency", "latency", "inference_time", "inferenceTime"),
    "memory_footprint": ("memoryFootprint", "memory_usage", "memoryUsage", "memory"),
    "power_consumption": ("powerConsumption", "power", "power_dissipation", "powerDissipation"),
    "mcu_platform": ("mcuPlatform", "mcu", "MCU", "microcontroller"),
    "flash_usage": ("flashUsage", "flash", "flash_occupancy"),
    "ram_usage": ("ramUsage", "ram", "RAM", "sram_usage"),
    "update_energy": ("updateEnergy", "energy_per_update", "calibration_energy", "energy_per_calibration_step"),
}
for _tpl in _TEMPLATES.values():
    for _f in _tpl["fields"]:
        extra = _EXTRA_ALIASES.get(_f["field"], ())
        if extra:
            merged = list(_f.get("aliases", []))
            for _alias in extra:
                if _alias and _alias not in merged:
                    merged.append(_alias)
            _f["aliases"] = merged



_EXTRA_ALIASES.update({
    "measurement_range": ("pressure_range", "full_scale", "fullScale"),
    "reference_uncertainty": ("chamber_accuracy", "reference_instrument_uncertainty", "reference_pressure_uncertainty"),
    "algorithm_type": ("algorithm_name", "method_name"),
    "model_structure": ("hidden_neurons", "hidden_units", "hidden_centers", "rbf_centers", "hidden_layers", "network_architecture"),
    "hyperparameters": ("learning_rate", "epochs", "batch_size", "optimizer", "c_parameter", "epsilon", "forgetting_factor"),
    "training_samples": ("calibration_samples", "calibration_sample_count", "simulation_samples", "simulation_sample_count", "calibration_points", "training_sample_count"),
    "sample_count": ("test_samples", "test_sample_count", "total_samples", "total_sample_count", "time_sample_count"),
    "test_conditions": ("temperature_condition", "test_temperature", "test_duration", "drift_test_duration", "sampling_rate", "sampling_interval", "sample_interval", "sampling_interval"),
    "validation_methods": ("real_bench_validation", "cross_device_validation", "cross_time_validation", "cross_batch_validation"),
    "power_consumption": ("active_power", "average_power", "embedded_power", "embedded_power_consumption"),
    "inference_latency": ("embedded_inference_latency", "inference_speed", "inference_time"),
})
for _tpl in _TEMPLATES.values():
    for _f in _tpl["fields"]:
        extra = _EXTRA_ALIASES.get(_f["field"], ())
        if extra:
            merged = list(_f.get("aliases", []))
            for _alias in extra:
                if _alias and _alias not in merged:
                    merged.append(_alias)
            _f["aliases"] = merged


def list_templates():
    """Return lightweight summaries of all available extraction templates."""
    summaries = _TemplateList()
    for template_id, template in _TEMPLATES.items():
        summaries.append({
            "templateId": template_id,
            "id": template_id,
            "label": template["label"],
            "version": template["version"],
            "description": template["description"],
            "fieldCount": len(template["fields"]),
            "groups": [group["group"] for group in template["groups"]],
            "groupDetails": copy.deepcopy(template["groups"]),
        })
    return summaries


def get_template(template_id):
    """Return a deep copy of a template definition (raises ValueError if unknown)."""
    if not isinstance(template_id, str) or template_id not in _TEMPLATES:
        raise ValueError(f"未知的提取模板: {template_id!r}")
    template = copy.deepcopy(_TEMPLATES[template_id])
    template["fieldCount"] = len(template["fields"])
    template["fieldNames"] = [item["field"] for item in template["fields"]]
    return template


def _template_or_raise(template_id):
    if not isinstance(template_id, str) or template_id not in _TEMPLATES:
        raise ValueError(f"未知的提取模板: {template_id!r}")
    return _TEMPLATES[template_id]


def _field_lookup(template):
    lookup = {}
    for item in template["fields"]:
        keys = [item["field"], item["label"], *item.get("aliases", ())]
        for key in keys:
            if isinstance(key, str) and key:
                lookup.setdefault(key, item)
                lookup.setdefault(key.lower(), item)
    return lookup


def field_definition(template_id, field_name):
    """Return one field metadata dict (by name/alias/label), or None if unknown."""
    template = _template_or_raise(template_id)
    if not isinstance(field_name, str) or not field_name.strip():
        return None
    lookup = _field_lookup(template)
    name = field_name.strip()
    item = lookup.get(name) or lookup.get(name.lower())
    if item is None:
        return None
    return copy.deepcopy(item)


def resolve_fields(template_id, requested_fields=None):
    """Resolve requested field names/aliases/labels to canonical field names.

    ``None`` returns every field in template order. Unknown fields raise
    ``ValueError`` instead of being silently dropped. Duplicate requests are
    deduplicated while preserving the caller's order.
    """
    template = _template_or_raise(template_id)
    if requested_fields is None:
        return [item["field"] for item in template["fields"]]
    if isinstance(requested_fields, str):
        parts = [part for part in requested_fields.replace("，", ",").replace("；", ",")
                 .replace(";", ",").split(",")]
        requested = [part.strip() for part in parts if part.strip()]
        if not requested and requested_fields.strip():
            requested = [requested_fields.strip()]
    elif isinstance(requested_fields, (list, tuple, set)):
        requested = list(requested_fields)
    else:
        raise ValueError("requested_fields 须为字段名数组或 None。")
    lookup = _field_lookup(template)
    resolved = []
    for item in requested:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"无效的字段名: {item!r}")
        name = item.strip()
        meta = lookup.get(name) or lookup.get(name.lower())
        if meta is None:
            raise ValueError(f"未知的提取字段: {name}")
        if meta["field"] not in resolved:
            resolved.append(meta["field"])
    return resolved


def validate_extracted_field(record):
    """Validate and normalise one extracted field record.

    Enforces:
    - ``status`` is one of ``EXTRACTION_STATUSES``;
    - ``verificationStatus`` defaults to ``"pending"`` and must be valid when
      supplied (manual review states are preserved);
    - ``not_reported`` / ``not_applicable`` never carry a numeric value (in
      particular never ``0``) — they are normalised to ``None``;
    - ``reported`` numeric values must be finite numbers (booleans rejected).

    Returns a new dict; raises ``ValueError`` for structural violations.
    """
    if not isinstance(record, dict):
        raise ValueError("提取字段记录须为对象。")
    out = dict(record)
    status = out.get("status", out.get("extractionStatus", "not_reported"))
    if status not in EXTRACTION_STATUSES:
        raise ValueError(f"无效的提取状态: {status!r}")
    out["status"] = status
    out.pop("extractionStatus", None)

    verification = out.get("verificationStatus", "pending")
    if verification is None:
        verification = "pending"
    if verification not in VERIFICATION_STATUSES:
        raise ValueError(f"无效的复核状态: {verification!r}")
    out["verificationStatus"] = verification

    value_type = out.get("valueType")
    if value_type is not None and value_type not in VALUE_TYPES:
        raise ValueError(f"无效的 valueType: {value_type!r}")

    if status in ("not_reported", "not_applicable"):
        out["numericValue"] = None
        out["unit"] = None
        out["evidenceId"] = None
        out["quote"] = None
    elif status == "conflicting":
        out["numericValue"] = None
    elif status == "reported" or status == "uncertain":
        numeric = out.get("numericValue")
        if numeric is not None:
            if isinstance(numeric, bool) or not isinstance(numeric, (int, float)):
                raise ValueError("numericValue 须为数值或 None。")
            if numeric != numeric or numeric in (float("inf"), float("-inf")):
                raise ValueError("numericValue 须为有限数值。")
            out["numericValue"] = float(numeric) if isinstance(numeric, float) else numeric
        if status == "uncertain" and numeric is not None:
            # Uncertain extraction keeps the parseable number only for display.
            out["numericValue"] = numeric

    quote = out.get("quote")
    if quote is not None and not isinstance(quote, str):
        raise ValueError("quote 须为字符串或 None。")
    evidence_id = out.get("evidenceId")
    if evidence_id is not None and not isinstance(evidence_id, str):
        raise ValueError("evidenceId 须为字符串或 None。")
    return out
