# -*- coding: utf-8 -*-
"""
零食商城 · AI 相关视图（2026-11-30 从 views.py 拆出）

为什么拆：
  1. views.py 已经 1300+ 行，改 AI 要在几百行业务代码里翻
  2. 职责分开：这里只有"调模型"的东西，没有业务 CRUD
  3. 面试官打开项目，看到 ai_views.py 就知道 AI 部分在哪

包含三个视图：
  · AiDescriptionView   —— AI 生成商品描述（管理端按钮，IsAdminUser）
  · AiSearchView        —— AI 导购 · 非流式（返回完整 JSON，备份通道）
  · AiSearchStreamView  —— AI 导购 · 流式 SSE（前端 ai.js 用的是这个）

共用零件（TOOLS / _search / _build_system / _save_history / _ask 等）
都写在 AiSearchView 里，流式版开头直接"借用"。
⚠️ 改这些零件，两个接口同时生效 —— 这是引用共用的两面性。
"""
import json
from datetime import date
import requests
from functools import partial

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.http import StreamingHttpResponse

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, IsAdminUser
from rest_framework import status

from product.models import Category, Product, Cart, Order


# ===== 2026-10-13：AI 生成商品描述（第一个 LLM 业务接口）=====
class AiDescriptionView(APIView):
    '''
    AI 生成商品描述：POST /snack/product/aiDescription
        管理端商品表单点「AI 生成」→ 拿到文案填进描述框。
        权限用 IsAdminUser：因为每次调用都消耗 token（花钱），不能开放给所有人。
    '''
    permission_classes = [IsAdminUser]

    def post(self,request):
        # ① 取前端传来的商品信息
        name = (request.data.get('name') or '').strip()
        if not name:
            return Response({'code':400,'msg':'商品名不能为空'})
        category = request.data.get('category') or '零食'
        price = request.data.get('price') or ''

        # ② 拼 prompt —— 这一步就是图里说的「数据注入」，
        #    是 AI 应用的业务价值所在：把「你的数据」塞进「通用模型」的嘴里
        prompt = (
            f'你是一个零食电商的文案专家，请为下面这个商品写一段吸引人的描述：\n'
            f'- 商品名称：{name}\n'
            f'- 所属分类：{category}\n'
            f'- 价格：{price} 元\n'
            f'要求：1) 100 字以内；2) 突出口感或卖点；3) 不要堆砌感叹号；'
            f'4) 只输出描述本身，不要任何前缀、解释或引号。'
        )

        # ③ 调大模型
        try:
            resp = requests.post(
                'https://api.siliconflow.cn/v1/chat/completions',
                headers = {'Authorization':f'Bearer {settings.LLM_API_KEY}'},
                json = {
                    'model':'Qwen/Qwen2.5-7B-Instruct',
                    'messages':[{'role':'user','content':prompt}],
                    'max_tokens':300,                 # 限制输出长度 ⇒ 控成本，也防跑飞
                    'temperature':0.8,              # 稍高 = 更有创意（0 会非常死板）
                },
                timeout = 30,            # 模型可能慢，必须设超时，否则请求会一直挂着
            )
            data = resp.json()

        except Exception as e:
            # ④ 外部服务失败 ≠ 我们的接口崩了，要给它包一层友好返回
            return Response({'code':500,'msg':f'AI 调用失败：{e}'})

        # ⑤ 按 OpenAI 规范取出文案
        content = data['choices'][0]['message']['content'].strip()
        return Response({'code':200,'msg':'操作成功','data':content})

# ===========================================================================
# AI 智能导购接口
class AiSearchView(APIView):
    '''POST /snack/product/aiSearch  {"question": "有什么不辣的零食"}

    2026-10-27：从「手搓」换成官方 tools 版
    - 不用再解析自由文本（tool_calls 是结构化的）
    - 不用再猜参数名（parameters.properties 已经限定）
    '''
    permission_classes = [IsAuthenticated]      # 导购是给用户的，不是管理员

    # API = 'https://api.siliconflow.cn/v1/chat/completions'
    # MODEL = 'Qwen/Qwen2.5-7B-Instruct'

    API = 'https://api.deepseek.com/v1/chat/completions'
    MODEL = 'deepseek-chat'

    WRITE_TOOLS = {'add_to_cart','remove_from_cart','update_quantity','cancel_order'}       # 白名单

    # ========== 工具说明书（给模型看的"菜单"）==========
    # 注意：这里声明的参数，必须和下面的 _search 完全一致
    '''
    骨架 ===================================================================================
        {
        'type': 'function',
        'function': {
            'name': '英文动词_名词',          # 全项目唯一，snake_case
            'description': '干什么。什么时候用。什么时候别用。',
            'parameters': {
                'type': 'object',
                'properties': {
                    '参数名': {
                        'type': 'string',      # string / integer / number / boolean
                        'description': '什么时候填它，别的时候怎么办',
                        # 'enum': ['a', 'b'],  # 取值有限时加，锁死选项
                    },
                },
                'required': ['必填的参数'],      # 没有就是 []
            },
        },
    },
    ===========================================================================================
    #	问题	            答案
    1	这个参数由谁提供？	用户/模型提供 → 写进 schema；系统提供（user_id）→ 绝不写
    2	它必填吗？	    函数签名里有默认值 → 不必填；没默认值 → 必填
    3	type 选什么？	数量 → integer；金额/价格 → number；名字/分类/枚举 → string
    4	要不要 enum？	取值有限且必须锁死时加（如 order_by 只允许两个值）
    5	description     写什么？	“什么时候填”，不是“是什么”
    '''
    TOOLS = [
        {
        'type': 'function',
        'function': {
            'name': 'search_product',
            'description': '按关键词/分类/价格查询【具体商品】，返回商品列表。'
                           '用户想看到买什么的时候用它，不要用 list_categories 代替',
            'parameters': {
                'type': 'object',
                'properties': {
                    'keyword':   {'type': 'string', 'description': '商品名或具体品类词，如"巧克力""薯片""饼干"。'
                                                                    '用户说一个具体东西时用它。'
                                                                    '注意：它和 category 是"同时满足"的关系，'
                                                                    '除非用户明确说"XX分类里的YY"，否则只填这一个'},
                    'category':  {'type': 'string', 'description': '店里的粗分类，只能是上面那10个之一。'
                                                                    '用户说的词不是分类名时，不要填它'},
                    'max_price': {'type': 'number',
                                  'description': '价格上限。用户说"X元以内/不超过X/便宜点"时填'},
                    'min_price': {'type': 'number',
                                  'description': '价格下限。用户说"X元以上/至少X/超过X"时填'},
                    'order_by':  {'type': 'string',
                                  'enum': ['price_asc', 'price_desc'],
                                  'description': '排序方式。用户问"最便宜/最低价/哪个便宜"填 price_asc；'
                                                 '问"最贵/最高价"填 price_desc。'
                                                 '不要自己比较价格，传这个参数让我来排'},
                },
                'required': [],
            },
        },
    },
        {                                    # ← 新增这道
            'type': 'function',
            'function': {
                'name': 'list_categories',
                'description': '列出店里所有商品分类及每类数量。用户问"有哪些分类/卖什么种类"时用'
                               '仅在用户明确问分类时用',
                'parameters': {'type': 'object', 'properties': {}, 'required': []},
            },
        },
        {            # ← 工具③：写操作
            'type':'function',
            'function':{
                'name':'add_to_cart',
                'description':'把商品加入当前用户的购物车。'
                               '只在用户明确说要买/要加购时调用',
                'parameters':{'type':'object',
                             'properties':{
                                 'name':{'type':'string',
                                        'description': '商品名，必须是 search_product 查出来的名字，一个字都不要改'},
                                 'qty':{'type':'integer','description':'数量，默认 1'},
                             },
                              'required':['name'],
                             },
                    },
        },
        {
            # ← 工具④：查购物车（只读）
            'type':'function',
            'function':{
                'name':'list_cart',
                'description':'查看当前用户购物车里有什么：商品名、单价、数量、小计、合计。'
                               '用户问"我买了什么 / 购物车里有什么 / 一共多少钱"时用',
                'parameters':{'type':'object','properties':{},'required':[]},
            },
        },
        {  # ← 工具⑤：从购物车移除（写）
            'type': 'function',
            'function': {
                'name': 'remove_from_cart',
                'description': '把某个商品从当前用户的购物车整条移除。'
                               '只在用户明确说"删掉/去掉/不要了/移除"时调用',
                'parameters': {'type': 'object',
                               'properties': {
                                   'name': {'type': 'string',
                                            'description': '商品名，必须是 list_cart 里出现过的名字'},
                               },
                               'required': ['name'],
                               },
            },
        },
        {  # ← 工具⑥：改数量（写）
            'type': 'function',
            'function': {
                'name': 'update_quantity',
                'description': '把购物车里某个商品的数量【直接设为】N 件（不是加 N 件）。'
                               '用户说"改成3个/数量改成2/只要1个"时用；'
                               '说"再加一个"要用 add_to_cart',
                'parameters': {'type': 'object',
                               'properties': {
                                   'name': {'type': 'string',
                                            'description': '商品名，必须是 list_cart 里出现过的名字'},
                               },
                               'qty': {'type': 'integer',
                                       'description': '目标数量，最少 1'},
                               'required': ['name','qty'],
                               },
            },
        },
        {  # ← 工具⑦：查我的订单（只读）
            'type': 'function',
            'function': {
                'name': 'list_my_orders',
                'description': '查看当前用户的订单列表：订单号、状态、金额、下单时间。'
                               '用户问"我买了什么/我的订单/订单到哪了/最近买的东西"时用',
                'parameters': {'type': 'object',
                               'properties': {
                                   'limit': {'type': 'integer',
                                             'description': '最多看几单，默认 5'},
                               },
                               'required': []},
            },
        },
        {   # ← 工具⑧：查某订单详情（只读）
            'type':'function',
            'function':{
                'name':'order_detail',
                'description':'查看某个订单的详情：买了什么、金额、状态、收货信息。'
                               'order_id 必须是 list_my_orders 返回的真实订单号（形如 OR2026...），'
                               '【绝对不许自己编】。用户说"最近那单/8月31号那单"时，'
                               '必须先用 list_my_orders 找到号，再调这个',
                'parameters':{'type':'object',
                              'properties':{
                                  'order_id':{'type':'string',
                                              'description':'订单号，必须是 list_my_orders 结果里的原值，一个字都不能差'},
                              },
                              'required':['order_id']},

            },

        },
        {  # ← 工具⑨：取消订单（写）
            'type': 'function',
            'function': {
                'name': 'cancel_order',
                'description': '取消某个还没发货的订单（把状态改成「已取消」）。'
                               '用户说"取消订单/不要这单了/把这单退掉"时用。'
                               'order_id 必须来自 list_my_orders 的真实订单号，【不许自己编】。'
                               '只有「待收货」「待支付」能取消；已支付/已完成/已取消的不能取消',
                'parameters': {'type': 'object',
                               'properties': {
                                   'order_id': {'type': 'string',
                                                'description': '订单号，必须是 list_my_orders 结果里的原值，一个字都不能差'},
                               },
                               'required': ['order_id']},
            },
        },
    ]

    def post(self,request):
        question = (request.data.get('question') or '').strip()
        if not question:
            return Response({'code':400,'msg':'问题不能为空'})

        msg = self._check_quota(request.user)
        if msg:
            return Response({'code': 429, 'msg': msg}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        # ① 把"我库里有什么分类"告诉它 —— 不告诉，它就瞎猜
        system = self._build_system()

        # ①.5 取这个用户的历史（存在 Redis 里，key 带 user.id ⇒ 天然隔离）
        # 会话号：前端传就按传的，没传就落到 default（旧调用不会坏）
        sid = str(request.data.get('session_id') or 'default').strip()[:32] or 'default'
        cache_key = f'ai_history:{request.user.id}:{sid}'
        history = cache.get(cache_key) or []

        msgs = ([{'role': 'system', 'content': system}]
                + history
                + [{'role': 'user', 'content': question}])
        '''
        完全等价于这种更好懂的写法：
        msgs = []
        msgs.append({'role': 'system', 'content': system})
        msgs.extend(history)                                   # ← 注意是 extend,里面的元素一个个倒进来（摊平）
        msgs.append({'role': 'user', 'content': question})
        '''

        # ② 分发表：工具名 → 方法（self. 已经绑定好了，可以直接调）
        handlers = {
            'search_product':self._search,
            'list_categories':self._list_categories,
            # partial 的作用：把一个参数预先固定住，剩下的留给别人传。
            # 等价于"先把 user 焊进去"，调用时只差 name 和 qty
            'add_to_cart':partial(self._add_to_cart,request.user.id),
            'list_cart':partial(self._list_cart,request.user.id),
            'remove_from_cart':partial(self._remove_from_cart,request.user.id),
            'update_quantity': partial(self._update_quantity, request.user.id),
            'list_my_orders': partial(self._list_my_orders, request.user.id),
            'order_detail':partial(self._order_detail,request.user.id),
            'cancel_order': partial(self._cancel_order, request.user.id),
        }

        products = []       # 最后要交给前端的那份
        total_count = 0      # ← 新增：符合条件的总数，前端显示"共 N 款"
        total_price = ''         # 购物车合计（只有 list_cart 会填）
        reply = ''

        # ③ 主循环：问 → 判 → 干 → 记
        for i in range(1,6):            # 最多 5 轮，保险丝
            try:
                msg = self._ask(msgs)
            except RuntimeError as e:
                print(f'[ai] 调用失败：{e}')  # 日志留痕，方便排查
                return Response({'code': 500, 'msg': 'AI 现在有点忙，稍后再试','total': total_count,
                                 'data': {'reply': '我这边暂时连不上，稍等一下再问我一次？',
                                          'products': products}})
            calls = msg.get('tool_calls')

            if not calls:               # 它答完了
                reply = msg.get('content') or ''
                break

            msgs.append(msg)            # 记：它这张单子

            for call in calls:          # 一轮可能点好几道菜
                name = call['function']['name']
                args = json.loads(call['function']['arguments'])
                '''
                json.loads() — 字符串 → Python 对象
                json.load() — 文件对象 → Python 对象
                json.dumps() — Python 对象 → 字符串
                json.dump() — Python 对象 → 写入文件
                '''

                if name not in handlers:  # 模型点了个菜单上没有的
                    result = {'error': f'没有这个工具：{name}'}
                else:
                    result = handlers[name](**args)

                if isinstance(result, dict) and 'products' in result:
                    products = result['products']
                    total_count = result.get('total',len(products))
                    total_price = result.get('total_price') or ''
                    print(f'[ai] {name}({args}) → 总共 {result["total"]} 条，显示 {result["shown"]} 条')
                else:
                    print(f'[ai] {name}({args}) → {len(result)} 项')

                msgs.append({
                    'role': 'tool',
                    'tool_call_id': call['id'],
                    'content': json.dumps(result, ensure_ascii=False),
                })
        # ④.5 存回去：去掉 system，只留最近 6 轮，30 分钟过期
        self._save_history(cache_key, msgs[1:])
        '''
        enumerate(turns)
        # → (0, turns[0]), (1, turns[1]), (2, turns[2]) ...   给每个元素配上序号
        
        for i, m in enumerate(turns)
        # → i 拿序号，m 拿元素
        
        if m['role'] == 'user'
        # → 只要 role 是 user 的
        
        [i for ...]
        # → 把 i 收集成列表
        -------------------------------------
        更笨、但最不容易看错的写法：
        user_idx = []
        for i in range(len(turns)):
            if turns[i]['role'] == 'user':
                user_idx.append(i)
        '''

        # ④ 收尾：模型没给话，自己拼一句
        if not reply:
            if products:
                reply = '推荐：' + '、'.join(p['name'] for p in products)
            else:
                reply = f'没找到符合「{question}」的商品，换个说法试试？'

        return Response({'code': 200, 'msg': '操作成功',
                         'data': {'reply': reply,
                                  'products': products,
                                  'total': total_count,
                                  'total_price': total_price}})

    def _search(self,keyword=None,category=None,max_price=None,min_price=None,order_by=None):
        '''工具本体：真的查数据库'''
        qs = Product.objects.select_related('category')

        # 泛词不该缩窄结果（2026-12-09 实测）：
        #   换 DeepSeek 后它会把"有什么零食"翻成 keyword='零食'，
        #   结果只出 2 款（库里 108 款）—— 用户以为店里就这么点东西
        #   泛问 = 没有具体品类，等价于"不筛关键词"
        if keyword and keyword.strip() in ('零食', '东西', '吃的', '商品', '小吃', '产品', '食物'):
            keyword = None

        if keyword:      # 模型传了 keyword 才进这个分支
            qs = qs.filter(Q(name__icontains=keyword)
                           | Q(description__icontains=keyword)
                           | Q(category__name__iexact=keyword))
            '''
            Q(name__icontains=keyword) —— 商品名字里包含这个关键词（icontains = 不区分大小写的 LIKE '%keyword%'）
            Q(description__icontains=keyword) —— 或者描述里包含'''

        if category:
            # 模型可能给 "甜食,饼干" 这种逗号串 —— 拆开，多个分类用「或」
            names = [c.strip() for c in category.replace('，', ',').split(',') if c.strip()]
            if names:
                q = Q()
                for n in names:
                    q |= Q(category__name__icontains=n)   # 多个分类用「或」拼起来,链式 filter() = AND，这里必须用 OR。
                qs = qs.filter(q)
            '''
            为什么要这么写？因为模型填的 category 可能是各种格式：
            模型可能填的             你要的效果
            "饼干"                  查分类名含"饼干"的商品
            "甜食,饼干"             查分类是"甜食"或"饼干"的商品
            "甜食，饼干"             同上，但用了中文逗号
            " 饼干 , 薯片 "          有空格、多余逗号
            '''
            '''
            输入：category = "甜食，饼干, 薯片 "
            ① .replace('，', ',')    → "甜食,饼干, 薯片 "
            ② .split(',')            → ["甜食", "饼干", " 薯片 "]
            ③ c.strip()              → 去空格 → "薯片"
            ④ if c.strip()           → 过滤掉空字符串
            最终：names = ["甜食", "饼干", "薯片"]
            '''
        if max_price:       # 价格过滤
            qs = qs.filter(price__lte=max_price)
        if min_price:
            qs = qs.filter(price__gte=min_price)

        # 排序：只认白名单
        ORDER = {'price_asc':'price','price_desc':'-price'}
        if order_by in ORDER:       # ← 不在白名单，就当成没传，悄悄忽略
            qs = qs.order_by(ORDER[order_by])

        # 原来是 return qs[:5]
        #  返回"小票"而不是 QuerySet
        # 理由：工具结果要 json.dumps 回喂给模型，QuerySet 序列化不了
        # 返回"小票"+ 总量，而不是 QuerySet
        # 理由① QuerySet 没法 json.dumps
        # 理由② 必须告诉模型"总共多少 / 我只给你看了几条"，否则它以为这些就是全部
        items = [{'name': p.name, 'price': str(p.price), 'desc': p.description}
                     for p in qs[:5]]
        return {'total': qs.count(), 'shown': len(items), 'products': items,      # 只返回前 5 条结果。为什么？防止模型一次拿到几百条商品，token 爆炸。
                # ⚠️ 这一行是给模型的"就近提醒"，不是给前端的数据：
                #    system 里的规则在上下文最前面，离生成位置远，7B 经常读了不照做
                #    （12/08：查完商品就自己编"我帮您加到购物车里了"）
                #    放在 tool 返回里 = 紧贴它要开口的位置，权重更高
                '_note': '以上仅为查询结果。你【没有】加购/删除/修改任何东西。'}
    '''
    完整 SQL 长什么样,假设模型填了 {"keyword":"薯片","max_price":15,"category":"膨化"}：
    
    SELECT product.*, category.name
    FROM product
    LEFT JOIN category ON product.category_id = category.id
    WHERE (product.name LIKE '%薯片%' OR product.description LIKE '%薯片%')
      AND (category.name LIKE '%膨化%')
      AND product.price <= 15
    ORDER BY ...   -- Django 默认按主键
    LIMIT 5;
    '''

    def _list_categories(self):
        '''工具本体②：统计每个分类有多少商品'''
        stat = {}
        for name in Product.objects.values_list('category__name',flat=True):
            if name:             # 没分类的商品跳过
                stat[name] = stat.get(name, 0) + 1
        return stat

    def _build_system(self):
        '''system 只写一份：非流式和流式都用它
        之前两份复制粘贴，改一边忘另一边（11/26 就漏了流式版）'''
        cats = list(Category.objects.values_list('name',flat=True))
        return (
            f'你是零食商城的导购助手。本店商品分类只有这些：{cats}\n'
            '你有九个工具：search_product（按关键词/分类/价格查商品）、'
            'list_categories（查有哪些分类、各多少个）、'
            'list_cart（查当前用户购物车里有什么）、'
            'add_to_cart（把商品加入当前用户的购物车）、'
            'remove_from_cart（把商品从购物车移除）、'
            'update_quantity（修改商品的数量）、'
            'list_my_orders（查当前用户的订单列表）、'
            'order_detail（查某个订单的详情）、'
             'cancel_order（取消一个还没发货的订单）。\n'
            '\n'
            '【怎么回答问题】\n'
            '前端会把商品渲染成卡片，名字和价格都在卡片上。\n'
            '你只回一句话，不要逐条复述商品名和价格。\n'
            '- 问"有什么零食/推荐点吃的"（没说具体品类）→ 说几款具体商品，'
            '【不要报分类清单】\n'
            '- 问"有哪些分类/卖什么种类" → 报分类\n'
            '- 问"最便宜/最贵" → 直接说那一款叫什么、多少钱\n'
            '- 问"多少钱" → 直接说价格\n'
            '\n'
            '【调哪个工具】\n'
            '- 问"有哪些分类/卖什么种类/都有什么类别" → list_categories\n'
            '- 问"XX分类里有哪些 / XX类有什么" → search_product，category 填那个分类名\n'
            '- 其余商品问题（有什么零食、多少钱、推荐） → search_product\n'
            '- 用户说"买/要/加购/加入购物车/来一个" → add_to_cart，'
            'name 填查出来的商品名（一个字都不要改）\n'
            '- 用户问"购物车里有什么/我买了什么/一共多少钱" → list_cart\n'
            '- 用户说"删掉/去掉/不要了/移除" → remove_from_cart，name 填购物车里的商品名\n'
            '- 用户说"改成N个/数量改成/只要N个" → update_quantity，qty 填目标数量\n'
             '- 用户问"我的订单/我买了什么/订单到哪了/最近买了什么" → list_my_orders\n'
            '- 用户问"某个订单的详情 / 那单买了什么 / 寄到哪了" → '
            '先 list_my_orders 拿订单号，再 order_detail\n'
            '- 【不许编订单号】order_id 只能从 list_my_orders 的结果里原样抄，'
            '抄错一个字就查不到\n'
             '- 用户说"取消订单/不要这单了/把这单退掉" → cancel_order；'
            '如果用户没给订单号，先 list_my_orders 拿号（不许自己编）\n'
            '\n'
            '【search_product 填什么参数】\n'
            '- 用户说的词完全等于上面某个分类名 → 填 category，keyword 留空\n'
            '- 否则 → 填 keyword，category 留空\n'
            '- 两个不要同时填（会同时生效，漏掉结果）\n'
            '\n'
            '【最重要的一条，回答之前必须先做到】\n'
            '上面说的"怎么回答"，前提是你手上已经有真数据。\n'
            '用户只要提到商品、价格、分类、推荐、有没有某样东西，'
            '你【必须先调用工具查库】，查完才能开口。\n'
            '你不知道店里有什么。没查库之前，你说的每一句都是编的。\n'
            '\n'
            '禁止说"让我查一下/我去查查"这种话 —— 要查就直接调工具，不要先声明。\n'
            '\n'
            '【最后一条，也是绝对红线：不许报告你做过的写操作】\n'
            '加购 / 删除 / 改数量，这三件事【都要用户点"确认"才会真的执行】。\n'
            '你没执行，就没有这些动作。\n'
            '所以你的回答里【绝对不能出现】这些词：\n'
            '已加入 / 已经加 / 已帮您加 / 已为您加 / 已删除 / 已移除 / 已改为 / 已修改\n'
            '你只能说："找到了"、"要帮你加吗？"、"已经提交，等你确认"。\n'
            '（12/08 实测：它查完商品就自己编了"我帮您加到购物车里了"，用户信了、去结算发现是空的）\n'
        )

    def _save_history(self,cache_key,turns):
        '''存历史：按"轮"截断到最近 6 轮（不能按条切，会切出孤儿 tool）'''
        user_idx = [i for i,m in enumerate(turns) if m.get('role') == 'user']
        if len(user_idx) > 6:
            turns = turns[user_idx[-6]:]
        cache.set(cache_key,turns,1800)

    def _check_quota(self,user):
        '''AI 导购限流：每人每天 20 次 / 全服每天 500 次，管理员（is_staff）不受限。
        超了返回一句提示（调用方包装成 429），没超返回 None。

        ===== 2026-12-17：为什么把 get→判断→set 换成 add→incr→decr =====
        【旧写法（有并发缝）】
            used = cache.get(key) or 0        # 读
            if used >= 20: return '…'         # 判断
            cache.set(key, used + 1, 86400)   # 写
          get / 判断 / set 是 Django 这边的三次调用，中间有空隙：
            两人同时来 → 都读到 19 → 都判断"没到 20" → 都放行 → 都写 20
            ⇒ 实际放出去 2 次，计数只涨 1（丢失更新/少计）→ 并发刷能多薅。
        【新写法（单命令原子）】
          ① add：key 不存在就写 0 带过期（django-redis 的 incr 要求 key 已存在，否
             则 ValueError）
          ② incr：Redis 一条命令把"读→加→写"一口气做完，返回新值
             Redis 是排队一条一条执行命令的（不是两条同时跑）→ 每人拿到的号唯一：
               A: INCR → 20（<=20 放行）；B: INCR → 21（>20 拦）
          ③ 所以判断写 > 20（第 20 次拿 20 放行，第 21 次拿 21 拦）
          ④ 被拦的这次要 decr 退回：先取号、再看号 —— 像取号机，
             叫到 21 号发现今天只发 20 个号 → 拒，并把 21 号作废，不算"已用次数"。
             （不退的话有人一直试，数字会 20→21→22…，就不是"用了几次"了）
        ⚠️ incr 本身是原子的；"incr + 判断 + decr"整段不是打包原子，
           但每人拿到的号唯一，所以不会少计（要全包得上 Lua 脚本）。
        '''
        if user.is_staff:
            return None

        today = date.today().isoformat()
        today_key = f'ai_quota:{user.id}:{today}'
        global_key = f'ai_quota:global:{today}'

        # add：key 不存在就写 0（86400 过期）；已存在不动（incr 要求 key 已存在）
        cache.add(today_key, 0, 86400)
        cache.add(global_key, 0, 86400)

        used = cache.incr(today_key)      # 原子 +1，返回新值（取号）
        if used > 20:                     # 第 21 次开始拦（第 20 次拿 20 放行）
            cache.decr(today_key)         # 被拒的这次不算：退号
            return '今日对话次数超出上限,明天再试一试吧。'

        gused = cache.incr(global_key)
        if gused > 500:
            cache.decr(global_key)        # 全局被拒：两个号都退，只记完整放行的
            cache.decr(today_key)
            return '今日AI模块已关闭,明天试试吧'

        return None

    def _add_to_cart(self,user,name,qty=1):
        '''工具本体③：真加购物车
        第一个参数 user 不由模型传，是 partial 预先焊进来的'''
        # ① 模型给的是名字，不是 id —— 先查出来
        product = Product.objects.filter(name__icontains=name).first()
        if not product:
            return {'error': f'没找到商品：{name}，先用 search_product 查一下'}

        # ② 车里已有这个商品 → 数量累加；没有 → 新建一条
        item = Cart.objects.filter(user_id=user,product=product).first()
        if item:
            item.quantity += qty
            item.save()
        else:
            Cart.objects.create(user_id=user,product=product,quantity=qty)

        n = Cart.objects.filter(user_id=user).count()
        # ③ 回执：让它能说清"加了几件、车里现在几件"
        return {'ok': True,
                'name': product.name,
                'qty': qty,
                'cart_count': n,
                'reply': f'好的，已加入「{product.name}」×{qty}，购物车现有 {n} 种商品。'}

    def _remove_from_cart(self,user,name):
        '''工具本体⑤：把某个商品从购物车整条移除（写操作）
        注意：是"整条删"，不是"减一件"——减数量是另一个工具'''
        item = Cart.objects.filter(user_id=user,product__name__icontains=name).select_related('product').first()
        if not item:
            return {'ok':False,'msg': f'购物车里没有「{name}」'}

        pname = item.product.name
        item.delete()
        n = Cart.objects.filter(user_id=user).count()
        return {'ok': True,
                'removed': pname,
                'cart_count': n,
                'reply': f'好的，已从购物车移除「{pname}」，还剩 {n} 种商品。'}

    def _update_quantity(self, user, name, qty):
        '''工具本体⑥：把购物车里某个商品的数量【设为】qty（不是加 qty）'''
        item = Cart.objects.filter(user_id=user, product__name__icontains=name).select_related('product').first()
        if not item:
            return {'ok': False, 'msg': f'购物车里没有「{name}」'}

        if qty <= 0:
            return {'ok': False, 'msg': f'数量最少 1 件。要删「{name}」的话，说"删掉{name}"。'}

        item.quantity = qty  # 赋值是一个动作
        item.save()  # 落库是另一个动作  ← 两件事，两行

        pname = item.product.name
        sub = item.product.price * item.quantity
        n = Cart.objects.filter(user_id=user).count()
        return {'ok': True,
                'name': pname,
                'qty': item.quantity,
                'subtotal': str(sub),
                'cart_count': n,
                'reply': f'好的，「{pname}」已改为 {item.quantity} 件，小计 {sub} 元，购物车现有 {n} 种商品。'}

    # add_to_cart      → 在原有基础上【加】 N     （累加）
    # update_quantity  → 直接【设为】 N           （覆盖）

    def _list_my_orders(self,user,limit=5):
        '''工具本体⑦：查当前用户的订单列表（只读）
        注意：order_id 是字符串主键（OR2026111210...），不是自增 id'''
        # 只查这个人的 —— 跟 _list_cart 同一个过滤方式
        # Order 的 Meta 里 ordering = ['-create_time']，所以 [:limit] 天然是"最近 N 单",不用手动 .order_by()
        #
        # 【user_id=user 到底是哪种写法】（2026-12-11 实测确认）
        #   这里的 user 不是 User 对象，是【整数 id】——
        #   因为 handlers 里写的是 partial(self._list_my_orders, user_id)
        #   三种写法在 Django 里【全都等价】，实测都返回同样的条数：
        #       filter(user_id=user.id)   整数传 id 列    ✅
        #       filter(user_id=user)      对象传 id 列    ✅ Django 自动取 pk
        #       filter(user=user.id)      整数传外键字段  ✅ Django 自动当 pk
        #   安全性三者一样（都是参数化查询，没有注入差别），差别只在可读性：
        #   user_id=整数 一眼看出"这是 id 列"，最不容易混。
        #   ⚠️ 真正的安全点在别处：user 来自 request.user（partial 焊死的），
        #      模型传不进来 ⇒ 越权在数据层就被堵死，不靠上层写 if 判断
        qs = Order.objects.filter(user_id=user)

        rows = []
        for o in qs[:limit]:            # 切片触发 SQL（LIMIT 5），此时才真正查数据库
            rows.append({'order_id': o.order_id,              # 字符串主键，别写成 o.id
                         'status': o.status,        # 订单状态（待支付/已支付/已发货/已完成/已取消）
                         'total_amount': str(o.total_amount),    # Decimal → str，避免 JSON 序列化时精度问题
                         'product_count': o.product_count,  # 商品件数（不是种类数）
                         'create_time': o.create_time.strftime('%Y-%m-%d %H:%M')})      # datetime → 可读字符串

        # ⚠️ total 必须在切片【之前】算，不能写成 qs[:limit].count()
        #   Django 的切片会变成 SQL 的 LIMIT，切片之后 count() 只数切片里那几条：
        #     qs.count()       → 6（全部，这才是"一共几单"）
        #     qs[:5].count()   → 5（永远等于显示条数，total 这个字段就废了）
        #   另外：切片之后不能再 filter()，会报
        #     TypeError: Cannot filter a query once a slice has been taken
        return {'total': qs.count(),          # 一共几单
                'shown': len(rows),           # 这次给你看了几单
                'orders': rows,               # ⚠️ 不叫 products,会被当成购物车卡片渲染 → 前端显示一堆空白行
                '_note': '以上仅为订单查询结果。你【没有】下单/取消/修改任何订单。'}
    def _order_detail(self,user,order_id):
        '''工具本体⑧：查某个订单的详情（只读）
        ⚠️ 必须【同时】按 user_id + order_id 过滤 ——
        只按订单号查，等于"知道单号就能看别人订单"（OWASP 里的 IDOR）
        只写 order_id = 知道单号就能看别人的（IDOR）。
        '''
        # 双条件：是"我的"订单，且是"这个号"
        o = Order.objects.filter(user_id=user,order_id=order_id).first()
        if not o:
            # 订单不存在 / 不是你的 —— 两种情况回同一句，不透露"这个单存在但归别人"
            return {'ok': False, 'msg': '没找到这个订单，订单号可能不对，或者不属于你。'}

        items = []
        for p in o.products.all():          # related_name='products'，但返回的键名不能叫 products
            items.append({'name': p.name,
                          'price': str(p.price),
                          'qty': p.quantity,
                          'subtotal': str(p.price * p.quantity)})

        # 手机号脱敏：用户要确认订单，但没必要在聊天里念出完整号码
        phone = o.phone or ''
        if len(phone) >= 7:
            phone = phone[:3] + '****' + phone[-4:]

        return {'order_id':o.order_id,
                'status':o.status,
                'total_amount':str(o.total_amount),
                'product_count':o.product_count,
                'receiver':o.name,           # ⚠️ Order.name 是【收货人】，不是商品名
                'phone':phone,
                'address':o.address,
                'create_time':o.create_time.strftime('%Y-%m-%d %H:%M'),
                'items':items,          # ⚠️ 不叫 products（会被当成购物车卡片）
                '_note':'以上仅为订单查询结果。你【没有】修改/取消任何订单。',}

    def _cancel_order(self,user,order_id):
        '''工具本体⑨：取消订单（写操作 → 会被拦下，等用户点确认才真执行）
        安全：跟 _order_detail 一样 user_id + order_id 双条件；不是自己的单统一"没找到"。
        状态：只有还没发货的（待收货/待支付）能取消；已支付/已完成不能；已取消=幂等提示。'''
        o = Order.objects.filter(user_id=user,order_id=order_id).first()
        if not o:
            return {'ok': False, 'msg': '没找到这个订单，订单号可能不对，或者不属于你。'}

        if o.status == '已取消':
            return {'ok': True, 'reply': f'订单 {o.order_id} 已经取消过了，不用再取消。'}

        if o.status not in ('待收货', '待支付'):
            return {'ok': False, 'msg': f'这单现在是「{o.status}」，不能取消（只有还没发货的订单能取消）。'}

        o.status = '已取消'
        o.save(update_fields=['status'])
        return {'ok': True, 'order_id': o.order_id, 'status': o.status,
                'reply': f'好的，订单 {o.order_id} 已取消。'}


    def _list_cart(self,user):
        '''工具本体④：查当前用户的购物车（只读，不改任何东西）
        注意 user 这里传的是 user_id（整数），跟 _add_to_cart 一样'''

        # select_related：一次把商品信息也查出来，不然循环里每条都要再查一次库（N+1）
        items = Cart.objects.filter(user_id=user).select_related('product')

        rows, total = [],0
        for c in items:
            sub = c.product.price * c.quantity
            total += sub
            rows.append({'name':c.product.name,
                         'price':str(c.product.price),
                         'qty':c.quantity,
                         'subtotal':str(sub)})

        return {'total':len(rows),              # 有几种（前端卡片显示"共 N 款"）
                'total_price':str(total),       # 合计金额
                '_note':'以上仅为购物车查询结果。你【没有】加购/删除/修改任何东西。',
                'products':rows}

    # ========== 电话线：注意返回的是整个 message ==========
    def _ask(self, messages):
        try:
            r = requests.post(
                self.API,
                headers={'Authorization': f'Bearer {settings.LLM_API_KEY}'},
                json={'model': self.MODEL,
                      'messages': messages,
                      'max_tokens': 400,
                      'temperature': 0.2,
                      'tools': self.TOOLS},
                timeout=30,
            )
            return r.json()['choices'][0]['message']
        except Exception as e:
            raise RuntimeError(f'AI 调用失败：{e}')

    # ================流式电话线,不返回整段，一小块一小块 yield 出来===================
    def _ask_stream(self,messages):
        # 键名固定这几个：model / messages / max_tokens / temperature / stream
        # 带 s 的两个：messages、max_tokens  ← 每次照抄，别凭手感
        r = requests.post(
            self.API,
            headers={'Authorization':f'Bearer {settings.LLM_API_KEY}'},
            json={'model':self.MODEL,
                  'messages':messages,
                  'max_tokens':400,
                  'temperature':0.2,
                  'tools':self.TOOLS,
                  'stream':True},   # ① 给模型的
            stream=True,             # ② 给 requests 的
            timeout=30,
        )

        for line in r.iter_lines():
            # ① 空行跳过
            if not line:
                continue
            # ② bytes 要 decode('utf-8')
            line = line.decode('utf-8')
            # ③ 必须以 'data:' 开头，否则跳过
            if not line.startswith('data'):
                continue
            # ④ 去掉前缀 → strip() → 如果是 '[DONE]' 就 break
            data_str = line[len('data:'):].strip()
            if data_str == '[DONE]':
                break
            # ⑤ 否则 json.loads → 取 delta → 取 content
            chunk = json.loads(data_str)
            delta = chunk['choices'][0].get('delta',{})
            content = delta.get('content')
            # ⑥ content 有值就 yield
            if content:
                yield content

'''
        整个方法的工作过程:
        
        假设前端发来：
        POST /snack/product/aiSearch
        {"question": "有什么不辣的零食推荐"}
        
        第一次请求:
        msg = self._ask(msgs)    # ← 第一次联网
        
        此时发给模型的 msgs：
            [{'role': 'system', 'content': '你是零食商城的导购助手。\n本店商品的分类只有这些：[\'膨化食品\', \'糖果\', \'饮料\', \'辣味零食\']\n
            【硬规则】只要用户提到口味、价格、品类、推荐……你必须先调用工具 search_product……'},
            {'role': 'user', 'content': '有什么不辣的零食推荐'}]
        还附带了 tools=self.TOOLS（工具菜单）。
        
        🧠 模型的"内心独白"（第一次请求）
        收到任务了。让我看看……
        system 说：我是导购，店里分类有膨化食品、糖果、饮料、辣味零食。硬规则是——只要用户提到口味、推荐，我必须先调 search_product 查库，不许凭记忆回答。
        用户问："有什么不辣的零食推荐"
        分析：
        "不辣" → 这是口味词 ✅
        "零食推荐" → 这是推荐请求 ✅
        触发硬规则 → 我必须调工具
        我能直接回答吗？不能。我不知道店里具体有哪些不辣的商品。system 明确说了"不许凭记忆回答商品问题"。
        那调什么工具？search_product。
        传什么参数？
        keyword：用户说"不辣"，传 "不辣" ← 模型不知道函数里怎么筛，但它知道 keyword 是"商品名或口味词"
        category：不确定，不传
        max_price / min_price：没提价格，不传
        好，填单。
        
        输出的msg:
            {
                'role': 'assistant',
                'content': None,          # ← 没有自然语言内容
                'tool_calls': [{
                    'id': 'call_abc123',
                    'type': 'function',
                    'function': {
                        'name': 'search_product',
                        'arguments': '{"keyword":"不辣"}'    # ← 模型填的单
                    }
                }]
            }
        注意：content 是 None。模型这次没说一句话，只填了工单。
        
        代码做了什么（两次请求之间）:
            call = calls[0]
            args = json.loads(call['function']['arguments'])
            # args = {'keyword': '不辣'}
            
            items = self._search(**args)
            # → Django ORM 查数据库
            # → SELECT * FROM product WHERE name LIKE '%不辣%' OR description LIKE '%不辣%' LIMIT 5
            # → 假设返回：[原味薯片(¥5), 草莓软糖(¥8)]
            
            brief = [{'name': '原味薯片', 'price': '5', 'desc': '...'},
                     {'name': '草莓软糖', 'price': '8', 'desc': '...'}]
        
        然后：
            msgs.append(msg)     # 把模型第一次的回复（含 tool_calls）原样放回
            msgs.append({
                'role': 'tool',
                'tool_call_id': 'call_abc123',
                'content': '[{"name":"原味薯片","price":"5",...},{"name":"草莓软糖","price":"8",...}]'
            })
                
        第二次请求
        此时 msgs 的完整内容
        [
            # ① system
            {'role': 'system', 'content': '你是零食商城的导购助手。\n本店商品的分类只有这些：[\'膨化食品\', \'糖果\', \'饮料\', \'辣味零食\']\n...'},
        
            # ② user
            {'role': 'user', 'content': '有什么不辣的零食推荐'},
        
            # ③ assistant（第一次回复，含 tool_calls）
            {'role': 'assistant', 'content': None, 'tool_calls': [{
                'id': 'call_abc123',
                'function': {'name': 'search_product', 'arguments': '{"keyword":"不辣"}'}
            }]},
        
            # ④ tool（代码执行结果）
            {'role': 'tool', 'tool_call_id': 'call_abc123', 'content': '[{"name":"原味薯片","price":"5","desc":"..."},
                {"name":"草莓软糖","price":"8","desc":"..."}]'}
        ]
        
        🧠 模型的"内心独白"（第二次请求）
            又收到请求了。让我看看完整上下文……
            system：我是导购，硬规则是必须先查库。
            user：有什么不辣的零食推荐
            我之前：调了 search_product，keyword="不辣"
            tool 返回：查到了 2 个商品——原味薯片（5元）、草莓软糖（8元）
            好，现在我有了真实数据。system 说不许凭记忆回答，现在我有库里的真实结果了，可以组织回答了。
            怎么组织？
            语气：导购应该热情、友好
            内容：推荐这两个商品，说明它们不辣，提一下价格
            格式：自然语言，不用 JSON
            写回答。
        
        📤 模型第二次请求的实际输出（final）
            {
                'role': 'assistant',
                'content': '为您推荐以下不辣的零食：\n1. 原味薯片（¥5）—— 经典原味，酥脆不辣\n2. 草莓软糖（¥8）—— 香甜草莓味，
                    不含辣味\n都是店里销量不错的不辣选择哦！',
                'tool_calls': None       # ← 这次没有 tool_calls，直接给答案
            }
        注意：这次 tool_calls 没了，content 有内容。模型"交卷"了。
        
        
        '''

# ====================================================================================
# 流式
class AiSearchStreamView(APIView):
    '''流式版 AI 导购：边查边吐'''
    permission_classes = [IsAuthenticated]
    # permission_classes = [AllowAny]

    # 复用 AiSearchView 的工具菜单、电话线、查询方法
    TOOLS = AiSearchView.TOOLS
    API = AiSearchView.API
    MODEL = AiSearchView.MODEL
    _search = AiSearchView._search
    _list_categories = AiSearchView._list_categories
    _ask = AiSearchView._ask
    _ask_stream = AiSearchView._ask_stream
    WRITE_TOOLS = AiSearchView.WRITE_TOOLS  # ← 新增
    _build_system = AiSearchView._build_system  # ← 新增
    _save_history = AiSearchView._save_history  # ← 新增
    _add_to_cart = AiSearchView._add_to_cart  # ← 新增（原来漏了）
    _list_cart = AiSearchView._list_cart
    _remove_from_cart = AiSearchView._remove_from_cart
    _update_quantity = AiSearchView._update_quantity
    _list_my_orders = AiSearchView._list_my_orders
    _order_detail = AiSearchView._order_detail
    _check_quota = AiSearchView._check_quota
    _cancel_order = AiSearchView._cancel_order

    @staticmethod
    def _sse(event,data):
        '''拼一条 SSE 事件（注意：data 里的换行要逐行加前缀）'''
        body = '\n'.join(f'data: {line}' for line in str(data).split('\n'))
        return f'event:{event}\n{body}\n\n'

    def post(self,request):
        '''流式接口的"前台接待" —— 它自己几乎不干活，只做三件事：收参数、校验、把生成器交出去

        【一次请求的分工】
          ① post()              ：接收 POST → 校验 → 立刻返回一个"还在流"的响应（几毫秒就返回）
          ② _gen()              ：真正的活全在这里（查库 / 拦写操作 / 调模型），它是一个生成器
          ③ StreamingHttpResponse：把生成器包成 HTTP 响应，吐一块浏览器就收一块

        【为什么要拆成两个方法】
          Django 的视图必须尽快返回，不能一直挂着等模型写完。
          所以 post() 只负责"把管子接上"，内容由 _gen() 一点一点往里灌 ——
          跟 11/08 学的 yield 传送带是一个意思：做一件交一件。

        【为什么校验必须在开流之前】
          一旦 return 了 StreamingHttpResponse，HTTP 响应头就发出去了。
          这时候再说"问题为空"，已经改不回 400 了，只能往里塞一条 error 事件。
          ⇒ 能在开流前拦的，一律在开流前拦。
        '''
        question = (request.data.get('question') or '').strip()
        if not question:
            return Response({'code':400,'msg':'问题不能为空'})

        msg = self._check_quota(request.user)
        if msg:
            return Response({'code': 429, 'msg': msg}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        sid = str(request.data.get('session_id') or 'default').strip()[:32] or 'default'

        # content_type='text/event-stream' 是 SSE 的身份证：
        # 告诉浏览器"别攒着，来一点给我一点"。
        # ⚠️ 只有它还不够：Nginx 默认会把上游攒完再转发，那边要 proxy_buffering off
        #    （11/23 踩过：本地能流、上线不流，就是它）
        return StreamingHttpResponse(
            self._gen(request.user.id,sid,question),
            content_type='text/event-stream; charset=utf-8',
        )

    def _gen(self,user_id,sid,question):
        try:
            cache_key = f'ai_history:{user_id}:{sid}'
            pending_key = f'ai_pending:{user_id}:{sid}'

            # ==========================================================
            # 【第一步】先看 Redis 里有没有"待确认的单子"
            # ----------------------------------------------------------
            # 什么是"单子"：
            #   上一轮用户说"帮我加一个辣条"，模型想调 add_to_cart，
            #   但写操作被拦下了 —— 代码把 {工具名, 参数, call_id} 存进 Redis，
            #   5 分钟过期。key = ai_pending:{user_id}:{sid}
            #
            # 为什么这段放在最前面：
            #   用户说"确认"这两个字，根本不需要模型理解，代码就能决定怎么处理。
            #   放最前面 = 不联网、不花钱、98 毫秒结束
            #   （对比第一次请求 922ms，差的那 800ms 就是"调了模型"）
            # ==========================================================
            p = cache.get(pending_key)
            if p:
                # 历史里存的是不含 system 的部分；system 每次都要重新生成（分类会变）
                history = cache.get(cache_key) or []
                pname = p['args'].get('name','')

                # ----------------------------------------------------
                # 三种可能：① 取消  ② 确认  ③ 都不是（用户换话题了）
                #
                # ⚠️ 为什么【必须先判取消】：
                #   中文的否定词会被后面的词盖住 ——"不可以"里含"可以"，
                #   "不用加了"里含"加"。如果先判确认，这些都会被当成同意。
                #   ⇒ 否定词先判，这是所有关键词匹配的铁律。
                # ----------------------------------------------------
                if any(k in question for k in ('算了', '不用', '取消', '不要', '别')):
                    cache.delete(pending_key)          # 单子作废，不留后患
                    reply = f'好的，没有加「{pname}」'
                elif any(k in question for k in ('确认', '好的', '可以', '加吧', '是的')):
                    # 确认 → 按【单子上记的工具名】查表，找到对应函数再执行
                    # ⚠️ 这里千万不能写死 self._add_to_cart：
                    #   12/04 之前就是写死的，加了删除工具之后，
                    #   用户点"确认删除"会被执行成"加购" —— 只有一个写工具时看不出问题
                    writer = {
                        'add_to_cart':     self._add_to_cart,
                        'remove_from_cart':self._remove_from_cart,
                        'update_quantity': self._update_quantity,
                        'cancel_order': self._cancel_order,
                    }.get(p['name'])
                    cache.delete(pending_key)          # 不管成没成，单子都要作废
                    if not writer:
                        reply = '这个操作我暂时做不了'
                    else:
                        r = writer(user_id,**p['args'])
                        # 回执话术由工具自己给（它知道自己干了什么：加了还是删了）
                        reply = r.get('reply') or (
                            '好的，已处理。' if r.get('ok')
                            else f'没做成：{r.get("msg") or r.get("error") or "原因不明"}')
                else:
                    # 第三种：既不是确认也不是取消 —— 比如"那还有什么别的"
                    # 这张单子【先留着不删】，后面用户还能回来确认
                    reply = None        # reply 为 None ⇒ 不 return，继续往下走正常流程

                # reply 有值 = 这件事已经处理完了，不用再问模型
                # ⚠️ return 必须在 if reply 里面：
                #   写在外面的话，用户换话题时会被这个分支直接截断，得不到回答
                if reply:
                    history.append({'role': 'user', 'content': question})
                    history.append({'role': 'assistant', 'content': reply})
                    self._save_history(cache_key, history)
                    yield self._sse('text', reply)
                    return      # ★ 全程没调模型，done 由 finally 补发

            # ① 把"我库里有什么分类"告诉它 —— 不告诉，它就瞎猜
            # ①.5 取这个用户的历史（存在 Redis 里，key 带 user.id ⇒ 天然隔离）
            # 会话号：前端传就按传的，没传就落到 default（旧调用不会坏）
            cache_key = f'ai_history:{user_id}:{sid}'
            system = self._build_system()
            history = cache.get(cache_key) or []

            msgs = ([{'role': 'system', 'content': system}]
                    + history
                    + [{'role': 'user', 'content': question}])

            # ② 分发表：工具名 → 方法（self. 已经绑定好了，可以直接调）
            handlers = {
                'search_product': self._search,
                'list_categories': self._list_categories,
                'add_to_cart': partial(self._add_to_cart,  user_id),  # ← user_id 是整数，Django 认
                'list_cart':partial(self._list_cart,user_id),
                'remove_from_cart':partial(self._remove_from_cart,user_id),
                'update_quantity': partial(self._update_quantity, user_id),
                'list_my_orders': partial(self._list_my_orders, user_id),
                'order_detail': partial(self._order_detail, user_id),
                'cancel_order': partial(self._cancel_order, user_id),
            }

            products = []  # 最后要交给前端的那份
            total_count = 0  # ← 新增：符合条件的总数，前端显示"共 N 款"
            total_price = ''  # 购物车合计（只有 list_cart 会填）
            sent = False                    # 商品卡片发过没有

            # ③ 主循环：问 → 判 → 干 → 记
            used_tool = False    # 这一轮到底有没有【真的执行过】工具（兜底要用）

            # ③ 主循环：问 → 判 → 干 → 记
            for i in range(1, 6):  # 最多 5 轮，保险丝
                msg = self._ask(msgs)
                calls = msg.get('tool_calls')

                if not calls:  # 它答完了
                    break   # ← 不需要工具了，退出

                msgs.append(msg)  # 记：它这张单子

                for call in calls:  # 一轮可能点好几道菜
                    name = call['function']['name']
                    args = json.loads(call['function']['arguments'])
                    '''
                    json.loads() — 字符串 → Python 对象
                    json.load() — 文件对象 → Python 对象
                    json.dumps() — Python 对象 → 字符串
                    json.dump() — Python 对象 → 写入文件
                    '''

                    if name not in handlers:  # 模型点了个菜单上没有的
                        result = {'error': f'没有这个工具：{name}'}
                    elif name in self.WRITE_TOOLS:  # ★ 写操作：不执行，只记单子
                        cache.set(pending_key,
                                  {'name': name, 'args': args, 'call_id': call['id']},
                                  300)  # 5 分钟过期
                        result = {'status': 'pending_confirmation',
                                  'executed': False,
                                  'message': '【尚未执行】等待用户确认'}
                        print(f'[ai] 拦下 {name}({args})，已记单子')
                    else:
                        result = handlers[name](**args)
                        used_tool = True  # ← 明天用
                        print(f'[ai] {name}({args}) → {len(result)} 项')  # ← 今天先加

                    if isinstance(result, dict) and 'products' in result:
                        products = result['products']
                        total_price = result.get('total_price') or ''
                        total_count = result.get('total',len(products))

                    msgs.append({'role': 'tool',
                                'tool_call_id': call['id'],
                                'content': json.dumps(result, ensure_ascii=False),})

                # 这一轮跑完，有商品就发一张卡片
                if products and not sent:
                    yield self._sse('products',json.dumps(
                        {'products':products,'total':total_count,
                         'total_price':total_price},
                        ensure_ascii=False))
                    sent = True

                # 黄框返回 代码
                # 谁做了“取消还是加”的决定？→ 前面
                #   · 模型调了 cancel_order  → 被 WRITE_TOOLS 拦下 → 存单（name=cancel_order）
                #   · 或兜底代码建单（add/remove）
                #         ↓
                # 你看到的那段 if（在 _gen 里）
                #   · 读单子的 name
                #   · 按上表拼出 hint
                #   · yield _sse('pending', {action, args, hint})
                #         ↓
                # 前端（ai.js → index.vue）
                #   · onPending(o) → m.pending = o
                #   · 黄框显示 o.hint，挂两个按钮
                #   · 按钮本身不碰数据库，只发一句“确认”/“算了”
                #         ↓
                # 你点“确认” → 下一轮请求进 _gen 第①步
                #   · 读 Redis 单子 → 查 writer 表 → 调对应函数（比如 _cancel_order）
                #   · 这时才改数据库 → 回一句“好的，订单 … 已取消。”
                p = cache.get(pending_key)
                if p:
                    if p['name'] == 'cancel_order':
                        hint = f'要帮你取消订单 {p["args"].get("order_id", "")} 吗？'
                    else:
                        ACT = {'add_to_cart': '加', 'remove_from_cart': '删', 'update_quantity': '改'}
                        hint = f'要帮你{ACT.get(p["name"], "处理")}「{p["args"].get("name", "")}」吗？'
                    yield self._sse('pending', json.dumps({
                        'action': p['name'],
                        'args': p['args'],
                        'hint': hint,
                    }, ensure_ascii=False))
                    self._save_history(cache_key, msgs[1:])
                    return  # ← done 由 finally 发，这里不重复发

            # ==========================================================
            # 【兜底】这一轮一次工具都没调 ⇒ 不许它开口
            # ----------------------------------------------------------
            # 为什么需要这一步：
            #   7B 模型经常绕开工具直接"编" —— 编价格（"牛奶巧克力10元"，真实28.90）、
            #   编品牌（德芙、费列罗，店里根本没有）。
            #   调 prompt 治不住：system 里写着"没查库之前你说的每一句都是编的"，
            #   它读了照样编。⇒ 只能在代码上把这条路堵死。
            #
            # used_tool 是什么：
            #   主循环里【真的执行了】工具才置 True。
            #   被拦下的写操作（进 PENDING 那一支）不算 —— 它没真执行。
            # ==========================================================
            if not used_tool:
                # ① 最近 8 条消息里有没有 tool 结果？有 = "刚查过"
                #    这一条是给【追问】准备的：刚查完巧克力，接着问"多少钱"不该被拦
                recent_has_tool = any(m.get('role') == 'tool' for m in msgs[-8:])

                # ② 这句话是不是"要动手"的请求（加 / 删）
                #    ⚠️ 写意图【不能】被 recent_has_tool 放行：
                #      "看到过" ≠ "做过"。历史里有白巧克力，不代表加过。
                #      （12/04 就栽在这：上一句查过，这一句说"帮我加"，它直接答"已经加了"）
                write_words = ('加', '买', '来一个', '来两个', '删', '去掉', '移除', '不要了')
                is_write = any(w in question for w in write_words)

                # ③ 打招呼/寒暄 —— 本来就不该查库，让它自己说
                greet = ('你好', '您好', 'hello', '谢谢', '在吗',
                         '你是谁', '你能做什么', '你能干什么', '再见')

                if is_write:
                    # ==================================================
                    # 【代码替它建单】—— 12/07「代码替它查」的镜像
                    # --------------------------------------------------
                    # 12/09 实测：换成 DeepSeek 后，"帮我加一个白巧克力"
                    # 它仍然只查商品、不调 add_to_cart，然后反问"要帮你加吗"。
                    # ⇒ 大模型的幻觉少了，但"懒得动手"没少。
                    # 所以这里不再只是拦，而是代码替它把单子建好：
                    # 用户点"确认"照样能加上，流程不断。
                    # ==================================================
                    # 想动手却没调工具 → 直接承认没做成，绝不撒谎
                    is_remove = any(w in question for w in ('删', '去掉', '移除', '不要了'))
                    action = 'remove_from_cart' if is_remove else 'add_to_cart'

                    # ① 先解析数量（"加两个"→2）—— 必须在剥词之前，剥词会把数字剥掉
                    qty = 1
                    num_buf = ''
                    for ch in question:
                        if ch.isdigit():
                            num_buf += ch
                        elif num_buf:
                            break
                    if num_buf:
                        qty = int(num_buf)
                    else:
                        for cn,n in (('两', 2), ('二', 2), ('三', 3),
                                      ('四', 4), ('五', 5)):
                            if cn in question:
                                qty = n
                                break

                    # ② 剥掉指令词，剩下的当商品名
                    WRITE_STRIP = ('帮我', '给我', '麻烦', '请', '把',
                                    '加入购物车', '加到购物车', '放进购物车', '加购',
                                    '来一个', '来两个', '买一个', '买两个',
                                    '加一个', '加两个', '再来',
                                    '加', '买', '删掉', '删除', '去掉', '移除', '不要', '了',
                                    '个', '件', '盒', '包', '袋', '瓶',
                                    '一', '两', '二', '三', '四', '五', '六', '七', '八', '九', '十')
                    name_kw = question
                    for w in WRITE_STRIP:
                        name_kw = name_kw.replace(w, '')
                    name_kw = name_kw.strip()

                    # ③ 查库 —— 必须拿到【一条商品记录】，不是一堆
                    #    .first() 千万别漏：
                    #      filter() 返回的是 QuerySet（一堆），
                    #      后面要用的 prod.name / prod.id 只有【单条记录】才有。
                    #    漏了会怎样：prod 是 QuerySet，访问 prod.name 直接 AttributeError
                    #    （12/09 手打时漏过一次；当时恰好走的是"模型自己调工具"那条路，
                    #      兜底这条路没被触发，所以没炸出来 —— 属于埋着的雷）
                    prod = Product.objects.filter(name__icontains=name_kw).first()

                    if not name_kw:
                        reply = '要处理哪个商品？说个名字就行，比如"加一个白巧克力"。'
                    elif not prod:
                        reply = f'没找到「{name_kw}」这个商品，换个名字试试？'
                    else:
                        # ④ 建单子（格式跟主循环里那一支完全一样，只是 call_id 是假的）
                        #    args 的【键名】必须等于工具函数的形参名：
                        #      _add_to_cart(user, name, qty)   → 键名 name / qty
                        #      _remove_from_cart(user, name)   → 键名只有 name
                        #    因为确认时会 **p['args'] 展开成关键字参数（契约对齐）
                        args = {'name':prod.name} if is_remove else {'name':prod.name,'qty':qty}

                        # 单子存 Redis，5 分钟过期：
                        #   不放内存 —— gunicorn 多进程，下一句"确认"可能落到另一个 worker
                        #   name 是【工具名】不是商品名：确认时靠它查表分派到哪个函数
                        #   call_id 给 'manual' —— 这张单子是代码建的，不对应任何 tool_call
                        cache.set(pending_key,
                                  {'name':action,'args':args,'call_id':'manual'},300)

                        ACT = {'add_to_cart':'加','remove_from_cart':'删'}
                        # 发黄框（前端收到 pending 才渲染"确认/算了"两个按钮）
                        # 发完必须 return —— 不让模型再开口，话术 100% 由代码控制
                        yield self._sse('pending',json.dumps({
                            'action':action,
                            'args':args,
                            'hint':f'要帮你{ACT.get(action, "处理")}「{prod.name}」吗？',
                        },ensure_ascii=False))
                        self._save_history(cache_key,msgs[1:])
                        print(f'[ai] 兜底建单：{action}({args})')
                        return

                    # 走到这儿 = 没建成单子（没给名字 / 库里没有）
                    print('[ai] 兜底写意图未成单 | name_kw=', name_kw)
                    yield self._sse('text', reply)
                    msgs.append({'role': 'assistant', 'content': reply})
                    self._save_history(cache_key, msgs[1:])
                    return

                elif recent_has_tool or any(w in question.lower() for w in greet):
                    # 刚查过（追问）/ 只是寒暄 → 放行，交给模型正常生成
                    pass

                else:
                    # ==================================================
                    # ④ 【代码替它查】
                    # --------------------------------------------------
                    # 原来是：这里直接拦，回一句"这个我得查一下才能答"。
                    # 12/04 实测发现问题：模型压根没调工具，兜底只是把
                    # "它想瞎答" 变成了 "它答不了" —— 用户吃的是闭门羹，
                    # 问题一点没解决。
                    #
                    # 换个思路：既然它不查，就别指望它了，代码替它查一次。
                    #   分层原则：简单问题走规则，复杂问题走模型。
                    #   "有没有巴旦木"        → 规则能解（剥掉疑问词当关键词）
                    #   "20元以内不辣能当早餐" → 规则解不了，必须模型
                    #
                    # 顺带治好一个老毛病（11/27）：泛问"有什么零食"时模型
                    # 爱去调 list_categories，答成分类清单。走这条路之后，
                    # 泛问由代码直接查商品，根本不经过模型路由。
                    # ==================================================
                    # 剥掉疑问词/口语词，剩下的就是商品名
                    # ⚠️ 不要放单独的 "有" —— "有没有" 里含 "有"，会把词剥碎
                    STRIP_WORDS = ('有没有', '有什么', '有哪些', '还有没有',
                                   '多少钱', '什么价', '价格', '价钱',
                                   '有吗', '卖吗', '卖', '哪些', '都有', '你们', '店里',
                                   '这个', '那个', '一下',
                                   '吗', '呢', '呀', '吧', '的', '啊', '有',
                                   '？', '?', '，', ',', '。', '！', '!', ' ')

                    kw = question
                    for w in STRIP_WORDS:
                        kw = kw.replace(w, '')
                    kw = kw.strip()

                    # 剥完啥也不剩，或者剩下的只是"零食"这种泛称 → 泛问
                    GENERIC = ('', '零食', '东西', '吃的', '商品', '小吃', '产品')
                    is_generic = kw in GENERIC

                    try:
                        if is_generic:
                            r = self._search()                    # 泛问 → 直接给前 5 款
                        else:
                            r = self._search(keyword=kw)          # 定向 → 按关键词查
                    except Exception as e:
                        r = {'total': 0, 'shown': 0, 'products': []}
                        print('[ai] 兜底代查失败：', e)

                    label = '零食' if is_generic else kw

                    # ---- 第二层：剥词没剥干净时，拿【已知实体】去比对 ----
                    # 实测：'有巴旦木卖吗' 剥完是 '有巴旦木卖'，直接查 0 条，
                    # 但库里明明有「巴旦木」。靠继续堆剥离词表治不了（说法无穷）。
                    # 换个方向：不猜用户说了什么，而是看句子【提到了什么】——
                    # 拿库里的商品名 / 分类名去问题里比对，比中就按它查。
                    # 这等于一个最土但最稳的「实体识别」，108 个名字走一遍是微秒级。
                    if not r.get('total') and not is_generic:
                        hit_kind = hit_val = None
                        for pname in Product.objects.values_list('name', flat=True):
                            if pname and pname in question:
                                hit_kind, hit_val = 'keyword', pname
                                break
                        if not hit_kind:
                            for cname in Category.objects.values_list('name', flat=True):
                                if cname and cname in question:
                                    hit_kind, hit_val = 'category', cname
                                    break
                        if hit_kind:
                            try:
                                r = (self._search(category=hit_val) if hit_kind == 'category'
                                     else self._search(keyword=hit_val))
                                label = hit_val
                                print(f'[ai] 兜底实体命中：{hit_kind}={hit_val}')
                            except Exception as e:
                                print('[ai] 兜底实体查询失败：', e)

                    if r.get('total'):
                        # 先发卡片（跟正常工具结果一个格式，前端不用区分来源）
                        yield self._sse('products', json.dumps(
                            {'products': r['products'],
                             'total': r['total'],
                             'total_price': ''},        # 这个工具没有金额合计
                            ensure_ascii=False))
                        reply = f'「{label}」相关的有 {r["total"]} 款，先给你看这几款。'
                    else:
                        # 查不到分两种：
                        #   短词（"榴莲"）→ 像个商品名，只是没货
                        #   长句（"今天天气怎么样"）→ 根本不是在问商品
                        # 后者别再假装把它当商品查过了，直接承认边界
                        if len(label) > 6:
                            reply = '我只管零食导购，这个我答不了。想找什么零食，说个名字？'
                        else:
                            reply = f'没查到「{label}」相关的商品，换个词试试？'

                    print(f'[ai] 兜底代查：{label} → {r.get("total")} 条')

                    yield self._sse('text', reply)
                    # ⚠️ 历史里只留这句文本，不留商品数据 ——
                    #    没有 tool_call_id 就没法伪造一条 role:tool，
                    #    伪造了下次请求会 400（孤儿回复，11/11 学过）
                    msgs.append({'role': 'assistant', 'content': reply})
                    self._save_history(cache_key, msgs[1:])
                    return

            # ---------- ② 流式生成最终回答 ----------
            answer = ''
            for piece in self._ask_stream(msgs):
                answer += piece
                yield self._sse('text',piece)

            # ---------- ③ 存历史（和 post() 一样） ----------
            if answer:
                msgs.append({'role':'assistant','content':answer})
                turns = msgs[1:]        # ③ 去掉 system
                user_idx = [i for i,m in enumerate(turns) if m['role'] == 'user']       # ④ 找出所有"用户说话"的位置
                if len(user_idx) > 6:
                    turns = turns[user_idx[-6]:]                # ⑥ 从倒数第 6 个 user 开始切
                cache.set(cache_key,turns,1800)

        except Exception as e:
            yield self._sse('error', json.dumps({'msg': str(e)}, ensure_ascii=False))
        finally:
            yield self._sse('done', '')
'''
七步流水线
① question ──── 一句话（前端传来的）
     ↓ 拼 system + 历史
② msgs ──────── 一坨列表（要发给模型的东西）
     ↓ 问模型
③ msg ───────── 一次回答（要么是"我要查库"，要么是"这是我的答案"）
     ↓ 如果是"我要查库"
④ result ────── 查库结果（字典：total/shown/products）
     ↓ 如果里面有 products
⑤ products ──── 给前端的卡片（立刻发出去）
     ↓ 最后再流式问一次
⑥ text ──────── 一个个字（边收边发）
     ↓ 拼起来
⑦ answer ────── 完整回答（存回 Redis，下次接着聊）
=======================================================
四层图
┌─ ① 菜单层 ────────────────────────────────┐
│  TOOLS = [...]                            │  ← 告诉模型"你能点这两道菜"
│  说明书：名字、作用、参数                    │
└──────────────────┬────────────────────────┘
                   ↓ 随请求发出去
┌─ ② 点单层 ────────────────────────────────┐
│  calls = msg.get('tool_calls')            │  ← 模型说"我要查这个、还有这个"
│  它只点单，不干活                           │
└──────────────────┬────────────────────────┘
                   ↓ 你的代码接手
┌─ ③ 干活层 ────────────────────────────────┐
│  handlers[name](**args)                   │  ← 查表找函数，真去查库
│  handlers = {'名字': 函数对象}              │
└──────────────────┬────────────────────────┘
                   ↓
┌─ ④ 汇报层 ────────────────────────────────┐
│  msgs.append({'role':'tool',              │  ← 结果配好对，喂回去
│               'tool_call_id': ...,        │
│               'content': ...})            │
└───────────────────────────────────────────┘
'''

'''
┌─────────────────────────────────────────────────────────────────┐
│                    非流式 AiSearchView                          │
├─────────────────────────────────────────────────────────────────┤
│  ① 校验 → ② system → ③ Redis 历史 → ④ msgs                   │
│  ⑤ handlers 分发表                                              │
│  ⑥ for i in 1..6:                                              │
│       _ask(msgs)                                               │
│       ├─ 无 tool_calls → reply=content → break                 │
│       └─ 有 tool_calls → append msg → 执行工具 → append tool    │
│  ⑦ Redis 存历史                                                │
│  ⑧ 兜底：没 reply 就拼一句                                      │
│  ⑨ return JSON {reply, products, total}                         │
│  请求次数 = 循环轮数（1~5次 _ask）                               │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│                    流式 AiSearchStreamView                       │
├─────────────────────────────────────────────────────────────────┤
│  ① 校验 → ② system → ③ Redis 历史 → ④ msgs                   │
│  ② handlers 分发表                                              │
│  ③ for i in 1..6:   ← 和非流式完全一样的循环                    │
│       _ask(msgs)                                               │
│       ├─ 无 tool_calls → break                                 │
│       └─ 有 tool_calls → append msg → 执行工具 → append tool    │
│       每轮：有商品且没发过 → yield SSE products                  │
│  ④ _ask_stream(msgs)  ← 额外1次流式请求，边生成边 yield text    │
│  ⑤ yield event:done                                            │
│  ⑥ Redis 存历史                                                │
│  请求次数 = 循环轮数 + 1（循环内 _ask × N + 循环外 _ask_stream） │
└─────────────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────┐
│                    两边完全一样的部分                             │
├─────────────────────────────────────────────────────────────────┤
│  • system prompt                                                │
│  • Redis 历史存取逻辑                                           │
│  • handlers 分发表                                              │
│  • _search() 里的 order_by 白名单排序（比较价格就靠这个）        │
│  • 工具执行逻辑（_search / _list_categories）                    │
│  • 最多 5 轮工具调用保险丝                                      │
└─────────────────────────────────────────────────────────────────┘
'''